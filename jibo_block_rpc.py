"""Host side of the RAM loader's block mailbox (firmware/block-rpc.patch, wire format in
firmware/block-write.md): read, hash and compare-and-write 4 KiB blocks inside one partition.

``BlockRpc(transport, partition)`` is a device for ``jibo_blocks.write_changed_blocks``:
``read(offset, length)``, ``write(offset, data)`` and ``hashes(offset, count)``, byte offsets inside
the partition. ``write`` is compare-and-write: every block it overwrites must have been read or
hashed through this device first, and the loader refuses the whole request, writing nothing, if a
block no longer has that SHA-256. ``available(listing)`` says whether the loader has the mailbox.
"""
import hashlib
import secrets
import struct
import tempfile
from pathlib import Path

MARKER = "jibo-block-v1"
PARTITIONS = ("var", "services", "skills", "rootfsA", "rootfsB")
BLOCK = 4096
MAX_BLOCKS = 240     # per read or write request; keeps one request under 1 MiB
MAX_HASHES = 2048    # per hash request: 8 MiB of eMMC hashed while the host waits
READ, WRITE, HASH = 1, 2, 3
REQUEST = struct.Struct("<8sB16sI")
RESPONSE = struct.Struct("<8s16sBI32s")
REQUEST_MAGIC, RESPONSE_MAGIC = b"JIBOBK1\0", b"JIBOBR1\0"
STATUS = {1: "the loader rejected the request as malformed",
          2: "a block is outside the partition",
          5: "a block on Jibo changed since it was checked, so nothing was written",
          7: "Jibo's storage reported a read or write error",
          8: "an earlier block write failed; reload the loader before writing again"}


class BlockRpcError(Exception):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


def available(dfu_listing):
    """True when the loader lists the jibo-block-v1 marker (dfu-util -l text, or a set of alt names)."""
    if isinstance(dfu_listing, str):
        return 'name="{}"'.format(MARKER) in dfu_listing
    return MARKER in dfu_listing


def request(op, count, body, nonce=None):
    nonce = nonce or secrets.token_bytes(16)
    return REQUEST.pack(REQUEST_MAGIC, op, nonce, count) + body, nonce


def decode(response, nonce, body_size):
    if len(response) < RESPONSE.size:
        raise BlockRpcError("The block mailbox returned a truncated response.")
    magic, answered, status, size, digest = RESPONSE.unpack_from(response)
    body = response[RESPONSE.size:]
    if magic != RESPONSE_MAGIC or answered != nonce:
        raise BlockRpcError("The block mailbox response does not match the current request.")
    if status:
        raise BlockRpcError("Block mailbox: " + STATUS.get(status, "status {}".format(status)) + ".", status)
    if size != len(body) or size != body_size or hashlib.sha256(body).digest() != digest:
        raise BlockRpcError("The block mailbox response failed its size or SHA-256 check.")
    return body


class DfuUtil:
    """Mailbox transfers with dfu-util, like the file RPC's."""

    def __init__(self, port, dfu_util):
        self.port, self.dfu_util = port, dfu_util

    def download(self, alt, data):
        import jibo_dfu
        with tempfile.TemporaryDirectory(prefix="jibo-block-") as temp:
            path = Path(temp) / "request.bin"
            path.write_bytes(data)
            jibo_dfu.run_with_progress([self.dfu_util, "-d", "0955:701a", "--path", self.port, "-a", alt,
                                        "-D", str(path)], timeout=120, label="Sending a block request",
                                       download_size=len(data), allow_progress_completion=True, display=False)

    def upload(self, alt):
        import jibo_dfu
        with tempfile.TemporaryDirectory(prefix="jibo-block-") as temp:
            path = Path(temp) / "response.bin"
            jibo_dfu.run_with_progress([self.dfu_util, "-d", "0955:701a", "--path", self.port, "-a", alt,
                                        "-U", str(path)], timeout=120, label="Reading a block response",
                                       display=False)
            return path.read_bytes() if path.is_file() else b""


class BlockRpc:
    def __init__(self, transport, partition="var"):
        if partition not in PARTITIONS:
            raise BlockRpcError("The block mailbox only serves: " + ", ".join(PARTITIONS))
        self.transport, self.partition = transport, partition
        self.seen = {}  # block -> SHA-256 last read, hashed or written through this device

    def _call(self, op, count, body, body_size):
        data, nonce = request(op, count, body)
        self.transport.download("jibo-block-{}-in".format(self.partition), data)
        return decode(self.transport.upload("jibo-block-{}-out".format(self.partition)), nonce, body_size)

    def read(self, offset, length):
        if offset < 0 or length <= 0:
            raise BlockRpcError("Reads need a non-negative offset and a positive length.")
        first, end = offset // BLOCK, -(-(offset + length) // BLOCK)
        data = bytearray()
        for start in range(first, end, MAX_BLOCKS):
            blocks = range(start, min(end, start + MAX_BLOCKS))
            chunk = self._call(READ, len(blocks), b"".join(struct.pack("<I", b) for b in blocks),
                               len(blocks) * BLOCK)
            for i, block in enumerate(blocks):
                self.seen[block] = hashlib.sha256(chunk[i * BLOCK:(i + 1) * BLOCK]).digest()
            data += chunk
        skip = offset - first * BLOCK
        return bytes(data[skip:skip + length])

    def hashes(self, offset, count):
        if offset % BLOCK or offset < 0 or count <= 0:
            raise BlockRpcError("Hashes cover whole 4 KiB blocks.")
        first, found = offset // BLOCK, []
        for start in range(first, first + count, MAX_HASHES):
            n = min(MAX_HASHES, first + count - start)
            body = self._call(HASH, n, struct.pack("<I", start), n * 32)
            found += [body[i * 32:(i + 1) * 32] for i in range(n)]
        self.seen.update(zip(range(first, first + count), found))
        return found

    def write(self, offset, data):
        if offset % BLOCK or len(data) % BLOCK or not data or offset < 0:
            raise BlockRpcError("Block writes cover whole 4 KiB blocks.")
        first, count = offset // BLOCK, len(data) // BLOCK
        expected = [self.seen.get(block) for block in range(first, first + count)]
        if None in expected:
            raise BlockRpcError("Read or hash block {} before writing it.".format(first + expected.index(None)))
        # Each request is all-or-nothing on Jibo; check the whole span first when it needs several.
        if count > MAX_BLOCKS and self.hashes(offset, count) != expected:
            raise BlockRpcError("A block on Jibo changed since it was checked, so nothing was written.", 5)
        for start in range(0, count, MAX_BLOCKS):
            n = min(MAX_BLOCKS, count - start)
            body = b"".join(struct.pack("<I", first + i) + expected[i] + data[i * BLOCK:(i + 1) * BLOCK]
                            for i in range(start, start + n))
            readback = self._call(WRITE, n, body, n * 32)
            for i in range(start, start + n):
                self.seen.pop(first + i, None)
                written = hashlib.sha256(data[i * BLOCK:(i + 1) * BLOCK]).digest()
                if readback[(i - start) * 32:(i - start + 1) * 32] != written:
                    raise BlockRpcError("Block {} didn't read back as written.".format(first + i))
                self.seen[first + i] = written
