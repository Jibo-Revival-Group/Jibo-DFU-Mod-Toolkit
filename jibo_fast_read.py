"""Fast backups and writes over the RAM loader's vendor bulk interface (firmware/fast-read.patch,
wire format in firmware/fast-read.md).

``available(listing)`` says whether the loader has it; ``read_partition`` streams a range of one
partition through ``sink`` and returns the SHA-256 that both Jibo and this computer computed over it.
``write_partition`` writes a range from a file object and returns the SHA-256 both sides computed over
what was written (callers still read it back). Blocks are 512-byte sectors, so whole partitions are
always reachable. ``FastReadUnavailable`` is raised only before anything reached ``sink`` (or eMMC), so
callers can fall back to DFU. A write that fails partway is sent again from its start before it raises
``FastReadError``; after that error, reload the loader.
"""
import collections
import ctypes
import hashlib
import secrets
import struct
import time

import jibo_block_rpc
import jibo_dfu_libusb as dfu_libusb
import jibo_dfu_pipeline as pipeline

MARKER = "jibo-fast-read-v1"
INTERFACE = (0xFF, 0x4A, 0x46)    # vendor class, 'J', 'F': no OS binds it as a disk
PARTITIONS = jibo_block_rpc.PARTITIONS + ("recovery",)  # read-only, so wider than the mailbox
WRITE_PARTITIONS = jibo_block_rpc.PARTITIONS
BLOCK = 512
CHUNK = 128 * 1024
DEPTH = 4                         # bulk IN transfers in flight
WRITE_UNITS = 8                   # write chunks of 8 read chunks (1 MiB): one eMMC write each (loader max 16)
WRITE_TRIES = 4                   # sends of one write range before giving up
MAX_STALE = 16                    # leftover chunks of an abandoned stream skipped before ours starts
REQUEST = struct.Struct("<8sII16sQQB15x")
HEADER = struct.Struct("<4sBBxxIIQ32s8x")
REQUEST_MAGIC, HEADER_MAGIC = b"JIBOFR1\0", b"JFR1"
WRITE_REQUEST_MAGIC, WRITE_HEADER_MAGIC = b"JIBOFW1\0", b"JFW1"
DATA, ZERO, END, ERROR, READY = 1, 2, 3, 4, 5
UNAVAILABLE_STATUS = 6
STATUS = {1: "the loader rejected the request as malformed",
          2: "the range is outside the partition",
          6: "the partition is missing or failed the loader's partition-table checks",
          7: "Jibo's storage reported a read or write error",
          8: "an earlier fast write failed; reload the loader before writing again",
          9: "a write chunk arrived malformed or out of order"}
_BULK = 2
_ZEROS = bytes(CHUNK)


class FastReadError(Exception):
    """The fast read failed; data may already have reached the sink."""


class FastReadUnavailable(FastReadError):
    """No fast read here; nothing reached the sink, so use the DFU read instead."""


def available(dfu_listing_or_descriptor):
    """True for dfu-util -l text or alt names listing the marker, or USB descriptor bytes with the interface."""
    value = dfu_listing_or_descriptor
    if isinstance(value, str):
        return 'name="{}"'.format(MARKER) in value
    if isinstance(value, (bytes, bytearray, memoryview)):
        return _interface(bytes(value)) is not None
    return MARKER in value


def _interface(descriptors):
    """(interface number, bulk IN address, bulk OUT address) of the fast-read interface, or None."""
    found, offset = None, 0
    while offset + 2 <= len(descriptors):
        length, kind = descriptors[offset], descriptors[offset + 1]
        if length < 2 or offset + length > len(descriptors):
            return None
        if kind == 4 and length >= 9:
            if found and found[1] and found[2]:
                return found
            found = [descriptors[offset + 2], None, None] \
                if tuple(descriptors[offset + 5:offset + 8]) == INTERFACE else None
        elif kind == 5 and length >= 7 and found and descriptors[offset + 3] & 3 == _BULK:
            address = descriptors[offset + 2]
            found[1 if address & 0x80 else 2] = address
        offset += length
    return tuple(found) if found and found[1] and found[2] else None


def request(name, start_block, count, tag, magic=REQUEST_MAGIC, units=0):
    """units: a write's chunk size in read chunks (0 = one)."""
    return REQUEST.pack(magic, tag, 0, name.encode("ascii"), start_block, count, units)


def _open(port, run):
    """Open Jibo, claim the fast interface and return run(stream); FastReadUnavailable if that fails."""
    try:
        device = dfu_libusb.LibusbDevice(port)
    except Exception as exc:  # no libusb, no device, no permission: all mean "use DFU"
        raise FastReadUnavailable("Could not open Jibo for a fast transfer: {}".format(exc)) from exc
    try:
        try:
            found = _interface(device.descriptors())
            if not found:
                raise FastReadUnavailable("This loader has no fast-read interface.")
            device.claim(found[0])
        except pipeline.DfuTransferError as exc:
            raise FastReadUnavailable("Could not claim the fast-read interface: {}".format(exc)) from exc
        try:
            return run(_Stream(device, found[1], found[2]))
        finally:
            try:
                device.release(found[0])
            except pipeline.DfuTransferError:
                pass
    finally:
        device.close()


def read_partition(port, name, start_block, count, sink, progress=None):
    """Stream blocks [start_block, start_block + count) of partition name to sink(kind, offset, data_or_length):
    ('data', offset, bytes) or ('zero', offset, length), offsets in bytes from the partition start, in order.
    Returns the SHA-256 hex of the range; raises FastReadError if Jibo's and this computer's differ."""
    if name not in PARTITIONS:
        raise FastReadUnavailable("Fast read only serves: " + ", ".join(PARTITIONS))
    if not (isinstance(start_block, int) and isinstance(count, int) and start_block >= 0 and count > 0):
        raise ValueError("Fast read needs a non-negative start block and a positive count.")
    return _open(port, lambda stream: stream.run(name, start_block, count, sink, progress))


def write_partition(port, name, start_block, count, source, progress=None):
    """Write blocks [start_block, start_block + count) of partition name from source.read(), in order.
    Returns the SHA-256 hex of what was written; raises FastReadError if Jibo's and this computer's differ."""
    if name not in WRITE_PARTITIONS:
        raise FastReadUnavailable("Fast write only serves: " + ", ".join(WRITE_PARTITIONS))
    if not (isinstance(start_block, int) and isinstance(count, int) and start_block >= 0 and count > 0):
        raise ValueError("Fast write needs a non-negative start block and a positive count.")
    begin, first_error = source.tell(), None
    for attempt in range(WRITE_TRIES):
        source.seek(begin)
        try:
            # Again after a transfer Jibo got damaged or out of order: the same range is safe to rewrite, one chunk
            # in flight at a time so none can overtake another. After an eMMC error the loader refuses (status 8).
            return _open(port, lambda stream: stream.write(name, start_block, count, source, progress,
                                                           1 if attempt else DEPTH))
        except FastReadError as exc:
            if first_error is None and isinstance(exc, FastReadUnavailable):
                raise  # nothing was written yet
            first_error = first_error or exc
            if attempt + 1 < WRITE_TRIES:
                print("Part of a write didn't reach Jibo intact ({}). Sending it again…".format(exc), flush=True)
    raise first_error


class _Stream:
    def __init__(self, device, ep_in, ep_out):
        self.device, self.ep_in, self.ep_out = device, ep_in, ep_out
        self.pending = collections.deque()

    def _submit(self, endpoint, data=b"", size=0, urb=None):
        """Queue a bulk transfer; a completed urb is queued again with its own buffer."""
        if urb is None:
            urb = pipeline._Urb()
            buffer = ctypes.create_string_buffer(data, max(size, len(data)))
            urb.buffer, urb.buffer_length = ctypes.addressof(buffer), len(buffer)
            self.device.retain((urb, buffer))  # libusb may write into it until close() reaps it
        self.device.submit(urb, endpoint, dfu_libusb._LIBUSB_TRANSFER_TYPE_BULK)
        self.pending.append(urb)

    def _next(self):
        """The oldest transfer once it completes: (urb, status, bytes)."""
        deadline = time.monotonic() + pipeline.TRANSFER_TIMEOUT_SECONDS + 5
        while True:
            address = self.device.reap()
            if address is not None:
                break
            if time.monotonic() > deadline:
                raise FastReadError("The fast read stalled.")
            self.device.wait(0.1)
        urb = self.pending.popleft()
        if address != ctypes.addressof(urb):
            raise FastReadError("USB transfers completed out of order.")
        return urb, urb.status, ctypes.string_at(urb.buffer, max(urb.actual_length, 0))

    def run(self, name, start_block, count, sink, progress):
        tag = secrets.randbits(32)
        first = offset = start_block * BLOCK
        end = (start_block + count) * BLOCK
        digest = hashlib.sha256()
        started, stale = False, 0
        try:
            self._submit(self.ep_out, request(name, start_block, count, tag))
            _urb, status, _data = self._next()
            if status:
                raise FastReadError("Jibo didn't take the fast-read request (USB status {}).".format(status))
            for _ in range(DEPTH):
                self._submit(self.ep_in, size=HEADER.size + CHUNK)
        except (FastReadError, pipeline.DfuTransferError) as exc:
            raise FastReadUnavailable(str(exc)) from exc
        while True:
            try:
                urb, status, data = self._next()
            except (FastReadError, pipeline.DfuTransferError) as exc:
                if started:
                    raise FastReadError(str(exc)) from exc
                raise FastReadUnavailable(str(exc)) from exc
            if status:
                error = "A fast-read transfer failed (USB status {}).".format(status)
                raise FastReadError(error) if started else FastReadUnavailable(error)
            fields = HEADER.unpack_from(data) if len(data) >= HEADER.size else None
            if not fields or fields[0] != HEADER_MAGIC or fields[3] != tag:
                # A stream abandoned earlier may still have chunks queued on Jibo; they carry its tag.
                if started or stale >= MAX_STALE:
                    raise FastReadError("The fast read returned a chunk that isn't part of this request.")
                stale += 1
                self._submit(self.ep_in, urb=urb)
                continue
            _magic, kind, status, _tag, length, at, loader_sha = fields
            if kind == ERROR:
                message = "Fast read: " + STATUS.get(status, "status {}".format(status)) + "."
                if not started and status == UNAVAILABLE_STATUS:
                    raise FastReadUnavailable(message)
                raise FastReadError(message)
            started = True
            if at != offset:
                raise FastReadError("The fast read skipped or repeated data at byte {}.".format(offset))
            if kind == END:
                if offset != end or length or len(data) != HEADER.size:
                    raise FastReadError("The fast read ended early.")
                if loader_sha != digest.digest():
                    raise FastReadError("SHA-256 mismatch: Jibo read {}, this computer received {}.".format(
                        loader_sha.hex(), digest.hexdigest()))
                return digest.hexdigest()
            if kind not in (DATA, ZERO) or not 0 < length <= CHUNK or length % BLOCK or \
                    offset + length > end or len(data) != HEADER.size + (length if kind == DATA else 0):
                raise FastReadError("The fast read returned a malformed chunk at byte {}.".format(offset))
            if kind == DATA:
                payload = data[HEADER.size:]
                digest.update(payload)
                sink("data", offset, payload)
            else:
                digest.update(memoryview(_ZEROS)[:length])
                sink("zero", offset, length)
            offset += length
            if progress:
                progress(offset - first)
            self._submit(self.ep_in, urb=urb)

    def _status(self, tag, stale=0):
        """The next IN chunk of this request (header fields), skipping an abandoned stream's leftovers."""
        while True:
            self._submit(self.ep_in, size=HEADER.size + CHUNK)
            _urb, status, data = self._next()
            if status:
                raise FastReadError("A fast-write status transfer failed (USB status {}).".format(status))
            fields = HEADER.unpack_from(data) if len(data) >= HEADER.size else None
            if fields and fields[0] == HEADER_MAGIC and fields[3] == tag:
                return fields
            if stale >= MAX_STALE:
                raise FastReadError("The fast write got a chunk that isn't part of this request.")
            stale += 1

    def write(self, name, start_block, count, source, progress, depth=DEPTH):
        tag = secrets.randbits(32)
        try:
            self._submit(self.ep_out, request(name, start_block, count, tag, WRITE_REQUEST_MAGIC, WRITE_UNITS))
            _urb, status, _data = self._next()
            if status:
                raise FastReadError("Jibo didn't take the fast-write request (USB status {}).".format(status))
            fields = self._status(tag)
        except (FastReadError, pipeline.DfuTransferError) as exc:
            raise FastReadUnavailable(str(exc)) from exc
        if fields[1] == ERROR:
            message = "Fast write: " + STATUS.get(fields[2], "status {}".format(fields[2])) + "."
            # Nothing was written; an old loader calls the write request malformed.
            raise (FastReadUnavailable if fields[2] in (1, UNAVAILABLE_STATUS) else FastReadError)(message)
        if fields[1] != READY:
            raise FastReadUnavailable("The loader didn't accept the fast write.")
        digest, offset, end = hashlib.sha256(), start_block * BLOCK, (start_block + count) * BLOCK
        size = (WRITE_UNITS or 1) * CHUNK  # 0 = one read chunk, as the loader takes it
        sent = collections.deque()  # byte offsets reached as each in-flight chunk completes
        free = []  # completed chunk transfers, reused so memory stays at DEPTH chunks, not the whole write
        try:
            while offset < end or self.pending:
                if offset < end and len(self.pending) < depth:
                    data = source.read(min(size, end - offset))
                    if len(data) != min(size, end - offset) or len(data) % BLOCK:
                        raise FastReadError("The source ended before the write did.")
                    digest.update(data)
                    # Every chunk is a full-size transfer, so the loader's requests never end early.
                    chunk = HEADER.pack(WRITE_HEADER_MAGIC, DATA, 0, tag, len(data), offset, bytes(32))
                    payload = chunk + data + bytes(size - len(data))
                    if free:
                        urb = free.pop()
                        ctypes.memmove(urb.buffer, payload, len(payload))
                        self._submit(self.ep_out, urb=urb)
                    else:
                        self._submit(self.ep_out, payload)
                    offset += len(data)
                    sent.append(offset)
                    continue
                _urb, status, _data = self._next()
                if status:
                    raise FastReadError("A fast-write transfer failed (USB status {}).".format(status))
                free.append(_urb)
                done = sent.popleft()
                if progress:
                    progress(done - start_block * BLOCK)
            fields = self._status(tag)
        except pipeline.DfuTransferError as exc:
            raise FastReadError(str(exc)) from exc
        _magic, kind, status, _tag, _length, at, loader_sha = fields
        if kind == ERROR:
            raise FastReadError("Fast write: " + STATUS.get(status, "status {}".format(status)) +
                                " (at byte {}).".format(at))
        if kind != END or at != end:
            raise FastReadError("The fast write ended early.")
        if loader_sha != digest.digest():
            raise FastReadError("SHA-256 mismatch: Jibo wrote {}, this computer sent {}.".format(
                loader_sha.hex(), digest.hexdigest()))
        return digest.hexdigest()
