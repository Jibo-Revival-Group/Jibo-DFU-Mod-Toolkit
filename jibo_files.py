"""Personal backups (used by BEep): Jibo's own files copied out of his ext4 partitions one by one, and put back.

capture() reads only filesystem metadata (superblock, group descriptors, inode tables, folders, extent
blocks) and the wanted files' own data blocks through read(offset, length), the same device jibo_bench
edits through (block mailbox, slow mode, or a partition image), so the 11 GB skills partition isn't
read whole. restore() deletes each saved folder on Jibo and recreates it exactly as saved, writing only
changed blocks (jibo_bench.apply_edit); nothing outside the saved folders changes.
"""
import bisect
import struct
from pathlib import Path

import jibo_bench as bench
import jibo_calibration
import jibo_images as images

BLOCK = bench.BLOCK
CHUNK = 1 << 20
# The skills partition is /opt: his memories, photos, recordings, and the factory files (calibration).
FOLDERS = ("/jibo/Knowledge", "/jibo/Photos", "/jibo/Recordings", "/mfg")
KINDS = {0x4000: "dir", 0x8000: "file", 0xA000: "link"}
TYPE_BITS = {"dir": 0o040000, "file": 0o100000, "link": 0o120000}


def personal_roots():
    """{partition: paths} for a personal backup: FOLDERS on skills, and every calibration item the toolkit knows
    outside var (var is saved whole). 'rootfs' means the first root slot that has them."""
    roots = {"skills": list(FOLDERS)}
    for item in jibo_calibration.ITEMS:
        if item.partition == "var":
            continue
        paths = roots.setdefault(item.partition, [])
        if not any(item.image_path == p or item.image_path.startswith(p + "/") for p in paths):
            paths.append(item.image_path)
    return roots


class Tree(bench.Ext4):
    """Ext4 for copying files: metadata is read 4 KiB at a time (64 KiB ahead only inside inode tables, so no
    other file's data is ever read), file data straight from the device in long runs and not kept."""

    def __init__(self, read, size):
        self._tables = []  # no read-ahead until the group descriptors are known
        super().__init__(read, size)
        self._tables = None

    def unit(self, index):
        if index not in self.units:
            self._inside(index)
            count = self._ahead(index)
            data = self._read(index * BLOCK, count * BLOCK)
            if len(data) != count * BLOCK:
                raise bench.BenchError("Reading Jibo's partition returned {} bytes; expected {}.".format(
                    len(data), count * BLOCK))
            for i in range(count):
                self.units.setdefault(index + i, data[i * BLOCK:(i + 1) * BLOCK])
        return self.units[index]

    def _ahead(self, index):
        if self._tables is None:
            self._tables = []  # group() below reads single units
            self._tables = sorted((table * self.bs // BLOCK, -(-(table + self.itable_blocks) * self.bs // BLOCK))
                                  for table in (self.group(g)[2] for g in range(self.groups)))
        i = bisect.bisect_right(self._tables, (index, float("inf"))) - 1
        if i < 0 or index >= self._tables[i][1]:
            return 1
        return max(1, min(16, self._tables[i][1] - index, self.size // BLOCK - index))

    def meta(self, raw):
        mode, uid, size, _atime, _ctime, mtime = struct.unpack_from("<HHIIII", raw, 0)
        gid, = struct.unpack_from("<H", raw, 0x18)
        size_hi, = struct.unpack_from("<I", raw, 0x6C)
        uid_hi, gid_hi = struct.unpack_from("<HH", raw, 0x78)
        return {"type": KINDS.get(mode & 0xF000), "mode": mode & 0o7777, "uid": uid | uid_hi << 16,
                "gid": gid | gid_hi << 16, "mtime": mtime, "size": size | size_hi << 32}

    def runs(self, raw):
        """(first logical block, first physical block or None for an unwritten extent, count), in any order."""
        flags, = struct.unpack_from("<I", raw, 0x20)
        if flags & 0x10000000:  # shortcut: inline data isn't on Jibo's filesystems; read it if one ever has it
            raise bench.BenchError("A file on Jibo stores its data inline, which BEep doesn't copy yet.")
        if flags & 0x80000:
            return self._leaves(raw[0x28:0x28 + 60])
        pointers = struct.unpack_from("<15I", raw, 0x28)
        found, base, per = [(i, p, 1) for i, p in enumerate(pointers[:12]) if p], 12, self.bs // 4
        for depth, pointer in zip((1, 2, 3), pointers[12:]):
            found += self._pointers(pointer, depth, base)
            base += per ** depth
        return found

    def _pointers(self, pointer, depth, base):
        if not pointer:
            return []
        span, found = (self.bs // 4) ** (depth - 1), []
        for i, p in enumerate(struct.unpack("<{}I".format(self.bs // 4), self.block(pointer))):
            if p:
                found += [(base + i, p, 1)] if depth == 1 else self._pointers(p, depth - 1, base + i * span)
        return found

    def _leaves(self, node):
        magic, entries, _, depth = struct.unpack_from("<HHHH", node, 0)
        if magic != 0xF30A:
            raise bench.BenchError("A file on Jibo has a damaged extent tree, so BEep can't copy it.")
        found = []
        for i in range(entries):
            if depth:
                _, lo, hi = struct.unpack_from("<IIH", node, 12 + 12 * i)
                found += self._leaves(self.block(hi << 32 | lo))
            else:
                logical, length, hi, lo = struct.unpack_from("<IHHI", node, 12 + 12 * i)
                unwritten = length > 32768
                found.append((logical, None if unwritten else hi << 32 | lo, length - 32768 if unwritten else length))
        return found

    def data(self, raw, size):
        """A file's bytes in pieces: holes and unwritten extents as zeros, everything else read from Jibo."""
        pos = 0
        for logical, physical, count in sorted(self.runs(raw)):
            start = logical * self.bs
            if start >= size:
                break
            if physical is not None:
                self._inside((physical + count) * self.bs // BLOCK - 1)
            yield from _zeros(start - pos)
            end = min(start + count * self.bs, size)
            for at in range(start, end, CHUNK):
                n = min(CHUNK, end - at)
                if physical is None:
                    yield bytes(n)
                else:  # whole filesystem blocks: slow mode reads whole sectors
                    data = self._read(physical * self.bs + at - start, -(-n // self.bs) * self.bs)
                    yield data[:n]
            pos = end
        yield from _zeros(size - pos)

    def target(self, raw, size):
        flags, = struct.unpack_from("<I", raw, 0x20)
        if size < 60 and not flags & 0x80000:  # a short link lives in the inode itself
            return raw[0x28:0x28 + size]
        return b"".join(self.data(raw, size))


def _zeros(length):
    for at in range(0, max(0, length), CHUNK):
        yield bytes(min(CHUNK, length - at))


def capture(read, size, roots, add, log=print):
    """Copy each root (a folder with everything under it, or one file) of the ext4 filesystem behind
    read(offset, length) through add(entry, chunks) (jibo_j5b.Writer.add_file). Missing roots are skipped.
    Returns {"files", "bytes", "skipped"}."""
    tree, counts = Tree(read, size), {"files": 0, "bytes": 0, "skipped": 0}
    if not tree.state & 1 or tree.incompat & 0x4:
        log("This partition wasn't shut down cleanly, so its newest changes may be missing from the copy.")

    def visit(path, number):
        if "\n" in path:
            raise bench.BenchError("A file name on Jibo has a line break, so BEep can't copy it.")
        raw = tree.inode(number)
        entry = dict(tree.meta(raw), path=path)
        kind = entry["type"]
        if kind is None:  # device nodes, sockets and pipes aren't his data
            counts["skipped"] += 1
            return
        if kind == "dir":
            entry["size"] = 0
            add(entry)
            for name, child in sorted(tree.entries(raw)):
                visit(path + "/" + name, child)
        elif kind == "link":
            add(dict(entry, target=tree.target(raw, entry["size"]).decode("utf-8", "surrogateescape")))
        else:  # shortcut: a hard-linked file is copied once per name; none are expected in these folders
            add(entry, tree.data(raw, entry["size"]))
            counts["files"] += 1
            counts["bytes"] += entry["size"]

    for root in roots:
        number = tree.lookup(root)
        if number is None:
            log("Jibo has no " + root + "; nothing to copy there.")
        else:
            visit(root, number)
    return counts


def restore(device, size, file_set, chunks, work, log=print, reference=None):
    """Put a saved file set back on the partition behind device (read/write/hashes, like jibo_bench): each saved
    root is deleted and recreated with the saved contents, modes, owners and modification times. Roots the
    backup didn't find are left alone. chunks(entry) gives a saved file's bytes (jibo_j5b.Reader.file_chunks).
    reference: a whole copy of the partition as read(offset, length), read instead of Jibo."""
    work = Path(work)
    (work / "files").mkdir(parents=True, exist_ok=True)
    fs = bench.Ext4((reference or device).read, size, work / "sparse.img")
    fs.healthy()
    before = fs.allocated()
    entries = file_set["entries"]
    saved_roots = [root for root in file_set["roots"] if any(e["path"] == root for e in entries)]
    lines, times = [], []
    for root in saved_roots:
        lines += fs.removal(root)
        missing, parent = [], root.rsplit("/", 1)[0]
        while parent and fs.lookup(parent) is None:  # shortcut: missing parent folders get 0755 root:root
            missing.insert(0, parent)
            parent = parent.rsplit("/", 1)[0]
        lines += ["mkdir " + bench._q(path) for path in missing]
    for index, entry in enumerate(entries):
        path = bench._q(entry["path"])
        if entry["type"] == "dir":
            lines.append("mkdir " + path)
        elif entry["type"] == "link":
            lines.append("symlink " + path + " " + bench._q(entry["target"]))
        else:
            local = work / "files" / str(index)
            with local.open("wb") as out:
                for chunk in chunks(entry):
                    out.write(chunk)
            lines.append("write " + images._debugfs_arg(local) + " " + path)
        if entry["type"] != "link":
            lines.append("sif {} mode 0{:o}".format(path, TYPE_BITS[entry["type"]] | entry["mode"]))
        lines += ["sif {} uid {}".format(path, entry["uid"]), "sif {} gid {}".format(path, entry["gid"])]
        times.append("sif {} mtime @{}".format(path, entry["mtime"]))  # last: adding files changes a folder's time
    result = bench.apply_edit(device, fs, before, lines + times, work, log, label="files",
                              again="Restore the backup again")
    for local in (work / "files").iterdir():
        local.unlink()
    return dict(result, files=sum(e["type"] == "file" for e in entries))
