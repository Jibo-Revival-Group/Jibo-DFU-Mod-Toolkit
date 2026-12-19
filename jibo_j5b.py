"""Jibo 5x1 Backup (.j5b): partition images in one file, with runs of empty 4 KiB blocks stored as a count.

Format: docs/j5b.md. Writer takes data in order through sink(kind, offset, data_or_length), the same
signature the fast USB reader uses; plain DFU chunks go in as "data" and empty blocks are found here.
Reader expands partitions byte for byte (checked against their SHA-256) and reads any range through
the index without scanning the file. A personal backup also holds file sets: files copied out of a
partition's filesystem one by one (begin_files, then add_file for each), each with its own SHA-256.
"""
import bisect
import hashlib
import json
import os
import struct
import zlib
from pathlib import Path

MAGIC = b"JIBO5X1B"
END_MAGIC = b"J5BINDEX"
VERSION = (1, 1)  # 1.1 added file sets (index "files"); 1.0 readers ignore them
BLOCK = 4096
MAX_DATA = 1 << 20  # largest DATA record: bounds how far a random read scans from a map point
MAP_STEP = 1 << 20  # a map point at the first record starting at least this far past the last one
HEAD = struct.Struct("<8sHHII")  # magic, major, minor, block size, metadata length
TRAILER = struct.Struct("<QQ32s8s")  # index offset, index length, index SHA-256, end magic
RECORD = struct.Struct("<cI")  # b"D" + byte length, or b"Z" + count of empty 4 KiB blocks
DATA, ZERO = b"D", b"Z"
EMPTY = bytes(MAX_DATA)


class J5bError(Exception):
    pass


class Writer:
    """w = Writer(path, metadata); per partition: sink = w.begin(name, size) ... w.end(); then w.finish().
    Writes to <path>.part and renames it only in finish(), so an unfinished file never looks like a backup."""

    def __init__(self, path, metadata):
        self.path, self.partial = Path(path), Path(str(path) + ".part")
        self.partial.parent.mkdir(parents=True, exist_ok=True)
        self.out = self.partial.open("wb")
        meta = json.dumps(metadata, sort_keys=True).encode()
        head = HEAD.pack(MAGIC, VERSION[0], VERSION[1], BLOCK, len(meta)) + meta
        self.out.write(head + struct.pack("<I", zlib.crc32(head)))
        self.partitions, self.current, self.file_sets = [], None, []

    def begin(self, name, size):
        if self.current or any(p["name"] == name for p in self.partitions):
            raise J5bError("Partition {} was already started.".format(name))
        self.current = {"name": name, "size": size, "start": self.out.tell(), "map": []}
        # pos: bytes covered by written records; then pending zero blocks or pending data (never both);
        # tail: received bytes not yet a whole block; received: everything taken so far.
        self._pos, self._zeros, self._data, self._tail, self._received = 0, 0, bytearray(), bytearray(), 0
        self._hash, self._mark = hashlib.sha256(), -MAP_STEP
        return self.sink

    def sink(self, kind, offset, data_or_length):
        """kind 'data' with bytes, or 'zero' with a byte length; offsets in order from 0."""
        if self.current is None or offset != self._received:
            raise J5bError("Backup data arrived out of order at byte {}.".format(offset))
        if kind == "data":
            self._take(data_or_length)
        elif kind == "zero":
            length = data_or_length
            if self._tail:  # finish the half block first
                fill = min(length, BLOCK - len(self._tail))
                self._take(EMPTY[:fill])
                length -= fill
            whole = length - length % BLOCK
            if whole:
                self._flush_data()
                for start in range(0, whole, MAX_DATA):
                    self._hash.update(EMPTY[:min(MAX_DATA, whole - start)])
                self._zeros += whole // BLOCK
                self._received += whole
            if length % BLOCK:
                self._take(EMPTY[:length % BLOCK])
        else:
            raise J5bError("Unknown backup record kind: " + str(kind))
        if self._received > self.current["size"]:
            raise J5bError("More data than the {} partition holds.".format(self.current["name"]))

    def _take(self, data):
        self._received += len(data)
        self._hash.update(data)
        self._tail += data
        whole = len(self._tail) - len(self._tail) % BLOCK
        view, self._tail = memoryview(self._tail), self._tail[whole:]
        for start in range(0, whole, MAX_DATA):
            chunk = view[start:min(whole, start + MAX_DATA)]
            if chunk == EMPTY[:len(chunk)]:  # all empty: one compare in C
                self._flush_data()
                self._zeros += len(chunk) // BLOCK
                continue
            for at in range(0, len(chunk), BLOCK):
                block = chunk[at:at + BLOCK]
                if block == EMPTY[:BLOCK]:
                    self._flush_data()
                    self._zeros += 1
                else:
                    self._flush_zeros()
                    self._data += block
                    if len(self._data) >= MAX_DATA:
                        self._flush_data()

    def _record(self, kind, value):
        if self._pos - self._mark >= MAP_STEP:
            self.current["map"].append([self._pos, self.out.tell()])
            self._mark = self._pos
        self.out.write(RECORD.pack(kind, value))

    def _flush_zeros(self):
        while self._zeros:
            count = min(self._zeros, 0xFFFFFFFF)
            self._record(ZERO, count)
            self._zeros -= count
            self._pos += count * BLOCK

    def _flush_data(self):
        self._flush_zeros()
        if self._data:
            self._record(DATA, len(self._data))
            self.out.write(self._data)
            self._pos += len(self._data)
            self._data = bytearray()

    def end(self):
        """Close the current partition; returns its SHA-256 (hex)."""
        part = self.current
        if self._tail and self._received == part["size"]:  # a size that isn't whole blocks: the tail is data
            self._flush_zeros()
            if len(self._data) + len(self._tail) > MAX_DATA:
                self._flush_data()
            self._data += self._tail
            self._tail = bytearray()
        self._flush_data()
        if self._tail or self._pos != part["size"]:
            raise J5bError("The {} partition ended after {} of {} bytes.".format(part["name"], self._received, part["size"]))
        part.update(end=self.out.tell(), sha256=self._hash.hexdigest())
        self.partitions.append(part)
        self.current = None
        return part["sha256"]

    def begin_files(self, partition, roots):
        """Start a file set: the files under roots (paths inside partition's filesystem) follow as add_file calls."""
        if self.current:
            raise J5bError("Partition {} is still open.".format(self.current["name"]))
        self.file_sets.append({"partition": partition, "roots": list(roots), "entries": []})

    def add_file(self, entry, chunks=()):
        """entry: path, type (dir, file or link), mode, uid, gid, mtime, size, and target for a link. A file's
        bytes come as chunks, stored as they are right here; its offset and SHA-256 go into the index."""
        item, digest, length = dict(entry), hashlib.sha256(), 0
        if item["type"] == "file":
            item["at"] = self.out.tell()
            for chunk in chunks:
                self.out.write(chunk)
                digest.update(chunk)
                length += len(chunk)
            if length != item["size"]:
                raise J5bError("{} changed size while it was copied.".format(item["path"]))
            item["sha256"] = digest.hexdigest()
        self.file_sets[-1]["entries"].append(item)

    def abandon(self):
        """Drop the partition being written (a stopped read); the ones before it stay."""
        if self.current:
            self.out.seek(self.current["start"])
            self.out.truncate()
            self.current = None

    def finish(self, path=None, **extra):
        """Write the index and trailer, then move the file to path (default: the one given at the start)."""
        self.abandon()
        files = {"files": self.file_sets} if self.file_sets else {}
        index = json.dumps(dict(extra, partitions=self.partitions, **files), sort_keys=True).encode()
        at = self.out.tell()
        self.out.write(index + TRAILER.pack(at, len(index), hashlib.sha256(index).digest(), END_MAGIC))
        self.out.flush()
        os.fsync(self.out.fileno())
        self.out.close()
        target = Path(path or self.path)
        os.replace(self.partial, target)
        return target

    def close(self):
        """Give up: remove the unfinished file."""
        if not self.out.closed:
            self.out.close()
        self.partial.unlink(missing_ok=True)


def pack_file(writer, name, image, size=None, chunk=MAX_DATA):
    """Add a partition image file through the DFU path (plain data chunks); returns its SHA-256."""
    size = Path(image).stat().st_size if size is None else size
    sink = writer.begin(name, size)
    with open(image, "rb") as stream:
        for offset in range(0, size, chunk):
            sink("data", offset, stream.read(min(chunk, size - offset)))
    return writer.end()


class Reader:
    """Opens a .j5b and checks its header CRC and index SHA-256. partitions: {name: index entry}."""

    def __init__(self, path):
        self.path = Path(path)
        try:
            with self.path.open("rb") as stream:
                head = stream.read(HEAD.size)
                if len(head) < HEAD.size or head[:8] != MAGIC:
                    raise J5bError("{} is not a Jibo 5x1 Backup (.j5b) file.".format(self.path.name))
                _, major, minor, block, length = HEAD.unpack(head)
                if major != VERSION[0]:
                    raise J5bError("{} was saved by a newer BEep (format {}.{}). Update BEep to open it.".format(
                        self.path.name, major, minor))
                head += stream.read(length)
                crc = stream.read(4)
                if len(crc) < 4 or struct.unpack("<I", crc)[0] != zlib.crc32(head) or block != BLOCK:
                    raise J5bError("{} is damaged: its header doesn't match its checksum.".format(self.path.name))
                self.metadata = json.loads(head[HEAD.size:])
                self.data_start = stream.tell()
                stream.seek(0, os.SEEK_END)
                total = stream.tell()
                if total < self.data_start + TRAILER.size:
                    raise J5bError("{} didn't finish saving, so it can't be used.".format(self.path.name))
                stream.seek(total - TRAILER.size)
                at, length, digest, magic = TRAILER.unpack(stream.read(TRAILER.size))
                if magic != END_MAGIC or at + length + TRAILER.size != total or at < self.data_start:
                    raise J5bError("{} didn't finish saving, so it can't be used.".format(self.path.name))
                stream.seek(at)
                raw = stream.read(length)
            if hashlib.sha256(raw).digest() != digest:
                raise J5bError("{} is damaged: its index doesn't match its checksum.".format(self.path.name))
            self.index = json.loads(raw)
        except (OSError, ValueError, struct.error) as exc:
            raise J5bError("{} can't be read: {}".format(self.path.name, exc)) from exc
        self.index_at = at
        self.partitions = {item["name"]: item for item in self.index["partitions"]}
        self.file_sets = {item["partition"]: item for item in self.index.get("files", ())}

    def _entry(self, name):
        if name not in self.partitions:
            raise J5bError("This backup has no {} partition.".format(name))
        return self.partitions[name]

    def records(self, name, start=0, stream=None):
        """(kind, offset, bytes or length) from the first record at or before byte start."""
        part = self._entry(name)
        points = part["map"]
        i = bisect.bisect_right([p[0] for p in points], start) - 1
        offset, at = points[i] if i >= 0 else (0, part["start"])
        own = stream is None
        stream = stream or self.path.open("rb")
        try:
            stream.seek(at)
            while offset < part["size"]:
                if at >= part["end"]:
                    raise J5bError("{} is damaged: the {} partition is cut short.".format(self.path.name, name))
                head = stream.read(RECORD.size)
                kind, value = RECORD.unpack(head) if len(head) == RECORD.size else (b"?", 0)
                if kind == DATA and 0 < value <= MAX_DATA:
                    data = stream.read(value)
                    if len(data) != value:
                        raise J5bError("{} is damaged: the {} partition is cut short.".format(self.path.name, name))
                    yield "data", offset, data
                    offset += value
                elif kind == ZERO and value:
                    yield "zero", offset, value * BLOCK
                    offset += value * BLOCK
                else:
                    raise J5bError("{} is damaged inside the {} partition.".format(self.path.name, name))
                at += RECORD.size + (value if kind == DATA else 0)
            if offset != part["size"] or (start == 0 and at != part["end"]):
                raise J5bError("{} is damaged: the {} partition has the wrong length.".format(self.path.name, name))
        finally:
            if own:
                stream.close()

    def expand(self, name, out):
        """Write the whole partition to out (a path or a writable binary stream). Checks the SHA-256 and returns
        it; on a mismatch a file it created is removed. Empty blocks become holes in a new file."""
        part, digest = self._entry(name), hashlib.sha256()
        path = None if hasattr(out, "write") else Path(out)
        stream = path.open("wb") if path else out
        try:
            for kind, offset, value in self.records(name):
                if kind == "data":
                    digest.update(value)
                    stream.write(value)
                else:
                    for start in range(0, value, MAX_DATA):
                        piece = EMPTY[:min(MAX_DATA, value - start)]
                        digest.update(piece)
                        if path:
                            stream.seek(len(piece), os.SEEK_CUR)
                        else:
                            stream.write(piece)
            if path:
                stream.truncate()
            if digest.hexdigest() != part["sha256"]:
                raise J5bError("{} is damaged: the {} partition doesn't match its SHA-256.".format(self.path.name, name))
        except Exception:
            if path:
                stream.close()
                path.unlink(missing_ok=True)
            raise
        finally:
            if path and not stream.closed:
                stream.close()
        return part["sha256"]

    def verify(self, name):
        """True when the partition expands to its saved SHA-256 (nothing is written)."""
        try:
            self.expand(name, _Null())
            return True
        except J5bError:
            return False

    def read(self, name, offset, length):
        """length bytes of partition name from offset (short at the partition's end)."""
        part = self._entry(name)
        length = max(0, min(length, part["size"] - offset))
        out, end = bytearray(), offset + length
        if not length:
            return bytes(out)
        for kind, at, value in self.records(name, offset):
            size = len(value) if kind == "data" else value
            if at + size > offset:
                lo, hi = max(offset, at) - at, min(end, at + size) - at
                out += value[lo:hi] if kind == "data" else bytes(hi - lo)
            if at + size >= end:
                break
        return bytes(out)

    def file_chunks(self, entry):
        """A saved file's bytes, at most 1 MiB at a time; raises J5bError at the end if they don't match its SHA-256."""
        at, size, digest = entry["at"], entry["size"], hashlib.sha256()
        if at < self.data_start or at + size > self.index_at:
            raise J5bError("{} is damaged: {} points outside the file.".format(self.path.name, entry["path"]))
        with self.path.open("rb") as stream:
            stream.seek(at)
            for offset in range(0, size, MAX_DATA):
                chunk = stream.read(min(MAX_DATA, size - offset))
                digest.update(chunk)
                yield chunk
        if digest.hexdigest() != entry["sha256"]:
            raise J5bError("{} is damaged: {} doesn't match its SHA-256.".format(self.path.name, entry["path"]))

    def verify_files(self, partition):
        """True when every file of the partition's file set matches its SHA-256."""
        try:
            for entry in self.file_sets[partition]["entries"]:
                if entry["type"] == "file":
                    for _ in self.file_chunks(entry):
                        pass
            return True
        except J5bError:
            return False

    def source(self, name):
        """An object with read(offset, length), like jibo_bench.FileSource."""
        self._entry(name)
        return _Source(self, name)


class _Source:
    def __init__(self, reader, partition):
        self.reader, self.partition = reader, partition

    def read(self, offset, length):
        return self.reader.read(self.partition, offset, length)


class _Null:
    def write(self, data):
        return len(data)
