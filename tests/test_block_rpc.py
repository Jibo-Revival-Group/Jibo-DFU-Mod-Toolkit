"""The block mailbox (firmware/block-rpc.patch): jibo_block_rpc against a fake loader, and the loader's
own C request runner (compiled for the host from the patch) against the same fake, byte for byte.
cd tests && PYTHONPATH=.. python3 -m unittest test_block_rpc"""
import ctypes
import hashlib
import re
import shutil
import struct
import subprocess
import tempfile
import unittest
from pathlib import Path

import jibo_block_rpc as rpc
import jibo_blocks as blocks
from test_blocks import EXT4_TOOLS, make_var
import jibo_images as images

ROOT = Path(__file__).resolve().parents[1]
STUBS = Path(__file__).resolve().parent / "fakes/block_rpc_c"
BLOCK = 4096
PAD = 16                       # sectors of other partitions on each side
PART_SECTORS = 40 * 8 + 3      # 40 whole 4 KiB blocks plus a partial one the mailbox must not reach
HOST_CC = shutil.which("cc") or shutil.which("gcc")


def sha(data):
    return hashlib.sha256(data).digest()


def disk_image():
    return bytearray(bytes((i * 7 + i // 512) % 251 for i in range((2 * PAD + PART_SECTORS) * 512)))


class FakeLoader:
    """The loader's block mailbox as a DFU transport: a disk with one partition per name, the
    request/response alternatives, and the same checks as jibo_block_rpc.c, written independently."""

    def __init__(self, disk=None, drop_writes=False, fail_writes=False, partition="var"):
        self.disk = disk if disk is not None else disk_image()
        self.partitions = {partition: (PAD, PART_SECTORS)}
        self.drop_writes, self.fail_writes, self.poisoned = drop_writes, fail_writes, False
        self.response, self.events = None, []

    def partition_bytes(self, name="var"):
        start, size = self.partitions[name]
        return bytes(self.disk[start * 512:(start + size) * 512])

    def download(self, alt, data):
        op, count = (data[8], struct.unpack_from("<I", data, 25)[0]) if len(data) >= 29 else (None, None)
        self.events.append(("download", alt, len(data), op, count))
        match = re.fullmatch(r"jibo-block-(.+)-in", alt)
        self.response = None
        if not match or match.group(1) not in self.partitions:
            raise OSError("no such alternative: " + alt)
        response = self.run(*self.partitions[match.group(1)], data)
        if response is None:
            raise OSError("the loader refused the request")  # dfu-util sees a DFU error
        self.response = (match.group(1), response)

    def upload(self, alt):
        self.events.append(("upload", alt))
        match = re.fullmatch(r"jibo-block-(.+)-out", alt)
        if not match or not self.response or self.response[0] != match.group(1):
            raise OSError("no response for " + alt)
        return self.response[1]

    def run(self, start, size, request):
        if len(request) < 29 or request[:8] != b"JIBOBK1\0":
            return None
        op, nonce, count = request[8], request[9:25], struct.unpack_from("<I", request, 25)[0]
        entries = request[29:]
        last = size // 8

        def reply(status, body=b""):
            body = b"" if status else body
            return b"JIBOBR1\0" + nonce + bytes([status]) + struct.pack("<I", len(body)) + sha(body) + body

        def block_at(index):
            offset = (start + index * 8) * 512
            return bytes(self.disk[offset:offset + BLOCK])

        if op == 3:
            if not 0 < count <= 2048 or len(entries) != 4:
                return reply(1)
            first = struct.unpack("<I", entries)[0]
            if first >= last or count > last - first:
                return reply(2)
            return reply(0, b"".join(sha(block_at(first + i)) for i in range(count)))
        if op not in (1, 2):
            return reply(1)
        size_each = 4 if op == 1 else 4 + 32 + BLOCK
        if not 0 < count <= 240 or len(entries) != count * size_each:
            return reply(1)
        items = [entries[i * size_each:(i + 1) * size_each] for i in range(count)]
        indexes = [struct.unpack_from("<I", item)[0] for item in items]
        for i, index in enumerate(indexes):
            if index >= last:
                return reply(2)
            if op == 2 and index in indexes[:i]:
                return reply(1)
        if op == 1:
            return reply(0, b"".join(block_at(index) for index in indexes))
        if self.poisoned:
            return reply(8)
        if any(sha(block_at(index)) != item[4:36] for index, item in zip(indexes, items)):
            return reply(5)
        readback = b""
        for index, item in zip(indexes, items):
            if self.fail_writes:
                self.poisoned = True
                return reply(7)
            if not self.drop_writes:
                offset = (start + index * 8) * 512
                self.disk[offset:offset + BLOCK] = item[36:]
            readback += sha(block_at(index))
        return reply(0, readback)


# -- Wire vectors shared by the Python fake and the C runner -----------------------------------------

def nonce(n):
    return bytes([n]) * 16


def vectors(disk):
    part = lambda index: bytes(disk[(PAD + index * 8) * 512:(PAD + index * 8) * 512 + BLOCK])
    new = lambda n: bytes([n]) * BLOCK
    entry = lambda index, current, data: struct.pack("<I", index) + current + data
    req = lambda op, count, body, n: rpc.request(op, count, body, nonce(n))[0]
    return [
        ("read", req(1, 3, struct.pack("<3I", 0, 39, 7), 1)),
        ("hash range", req(3, 40, struct.pack("<I", 0), 2)),
        ("hash tail", req(3, 1, struct.pack("<I", 39), 3)),
        ("write", req(2, 2, entry(5, sha(part(5)), new(0xA5)) + entry(9, sha(part(9)), new(0x5A)), 4)),
        ("stale write", req(2, 2, entry(1, sha(part(1)), new(1)) + entry(2, sha(b"old"), new(2)), 5)),
        ("read past the end", req(1, 1, struct.pack("<I", 40), 6)),
        ("hash past the end", req(3, 2, struct.pack("<I", 39), 7)),
        ("write past the end", req(2, 2, entry(3, sha(part(3)), new(3)) + entry(40, sha(b""), new(4)), 8)),
        ("huge index", req(1, 1, struct.pack("<I", 0xFFFFFFFF), 9)),
        ("duplicate write", req(2, 2, entry(4, sha(part(4)), new(4)) + entry(4, sha(part(4)), new(5)), 10)),
        ("unknown op", req(9, 1, struct.pack("<I", 0), 11)),
        ("zero count", req(1, 0, b"", 12)),
        ("too many", req(1, 241, struct.pack("<241I", *range(241)), 13)),
        ("too many hashes", req(3, 2049, struct.pack("<I", 0), 14)),
        ("short body", req(1, 2, struct.pack("<I", 0), 15)),
        ("count overflow", req(2, 0x40000000, b"", 16)),
        ("bad magic", b"JIBOBK2\0" + req(1, 1, struct.pack("<I", 0), 17)[8:]),
        ("truncated", req(1, 1, struct.pack("<I", 0), 18)[:20]),
    ]


class CRunner:
    """drivers/dfu/jibo_block_rpc.c taken straight out of firmware/block-rpc.patch, built for the host."""

    def __init__(self, directory):
        patch = (ROOT / "firmware/block-rpc.patch").read_text()
        for name in ("drivers/dfu/jibo_block_rpc.c", "include/jibo_block_rpc.h"):
            body = patch.split("+++ b/" + name + "\n", 1)[1].split("\ndiff --git", 1)[0]
            lines = body.splitlines()[1:]  # the @@ line
            (Path(directory) / Path(name).name).write_text("\n".join(line[1:] for line in lines) + "\n")
        library = Path(directory) / "runner.so"
        subprocess.run([HOST_CC, "-shared", "-fPIC", "-O1", "-Wall", "-Werror", "-I", str(STUBS), "-I", str(directory),
                        "-o", str(library), str(STUBS / "harness.c"), str(Path(directory) / "jibo_block_rpc.c")],
                       check=True, capture_output=True)
        self.lib = ctypes.CDLL(str(library))
        self.sha = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p)(
            lambda data, length, out: ctypes.memmove(out, sha(ctypes.string_at(data, length)), 32))

    def run(self, disk, request, drop_writes=False, fail_writes=False):
        """(return code, response) with disk (a bytearray) updated in place."""
        buffer = (ctypes.c_uint8 * len(disk)).from_buffer(disk)
        self.lib.harness_init(self.sha, buffer, ctypes.c_ulonglong(len(disk) // 512), int(drop_writes), int(fail_writes))
        response = ctypes.create_string_buffer(61 + 240 * BLOCK)
        length = ctypes.c_uint(0)
        code = self.lib.harness_run(ctypes.c_ulonglong(PAD), ctypes.c_ulonglong(PART_SECTORS), request,
                                    ctypes.c_uint(len(request)), response, ctypes.c_uint(len(response)),
                                    ctypes.byref(length))
        del buffer
        return code, response.raw[:length.value] if code == 0 else None


@unittest.skipUnless(HOST_CC, "a host C compiler is required")
class LoaderCodeMatchesTheFakeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.runner = CRunner(self.temp.name)

    def test_every_vector_answers_byte_for_byte_like_the_fake(self):
        statuses = {}
        for name, request in vectors(disk_image()):
            c_disk, fake = disk_image(), FakeLoader()
            code, response = self.runner.run(c_disk, request)
            expected = fake.run(PAD, PART_SECTORS, request)
            with self.subTest(name):
                self.assertEqual(code == 0, expected is not None)
                self.assertEqual(response, expected)
                self.assertEqual(bytes(c_disk), bytes(fake.disk))
                statuses[name] = response[24] if response else None
        self.assertEqual(statuses, {
            "read": 0, "hash range": 0, "hash tail": 0, "write": 0, "stale write": 5, "read past the end": 2,
            "hash past the end": 2, "write past the end": 2, "huge index": 2, "duplicate write": 1, "unknown op": 1,
            "zero count": 1, "too many": 1, "too many hashes": 1, "short body": 1, "count overflow": 1,
            "bad magic": None, "truncated": None})

    def test_rejected_writes_leave_the_whole_disk_alone_and_a_good_one_only_its_blocks(self):
        original = disk_image()
        for name, request in vectors(original):
            disk = disk_image()
            self.runner.run(disk, request)
            changed = {i // BLOCK for i in range(0, len(disk), BLOCK) if disk[i:i + BLOCK] != original[i:i + BLOCK]}
            with self.subTest(name):
                # PAD is 16 sectors = 2 blocks, so partition block n is disk block n + 2.
                self.assertEqual(changed, {7, 11} if name == "write" else set())

    def test_failed_and_dropped_writes_match_the_fake(self):
        request = vectors(disk_image())[3][1]
        for flags in ({"drop_writes": True}, {"fail_writes": True}):
            c_disk, fake = disk_image(), FakeLoader(**flags)
            with self.subTest(**flags):
                self.assertEqual(self.runner.run(c_disk, request, **flags)[1], fake.run(PAD, PART_SECTORS, request))
                self.assertEqual(bytes(c_disk), bytes(fake.disk))
        # After a failed write both refuse every later write (status 8) but still read.
        fake.fail_writes = False
        for name, request in vectors(disk_image())[:4]:
            code, response = self.runner.run(disk_image(), request)
            with self.subTest("after failure: " + name):
                self.assertEqual(response, fake.run(PAD, PART_SECTORS, request))
                self.assertEqual(response[24], 8 if name == "write" else 0)


# -- Host side ---------------------------------------------------------------------------------------

class BlockRpcTests(unittest.TestCase):
    def setUp(self):
        self.loader = FakeLoader()
        self.device = rpc.BlockRpc(self.loader, "var")

    def test_reads_any_byte_range_inside_the_partition(self):
        data = self.loader.partition_bytes()
        self.assertEqual(self.device.read(0, BLOCK), data[:BLOCK])
        self.assertEqual(self.device.read(1024, 1024), data[1024:2048])
        self.assertEqual(self.device.read(3 * BLOCK - 5, BLOCK + 10), data[3 * BLOCK - 5:4 * BLOCK + 5])
        self.assertEqual(self.loader.events[0], ("download", "jibo-block-var-in", 29 + 4, 1, 1))

    def test_hash_range_finds_the_changed_blocks_without_reading_them(self):
        reference = self.loader.partition_bytes()
        for index in (2, 17, 39):
            offset = (PAD + index * 8) * 512
            self.loader.disk[offset] ^= 0xFF
        live = self.device.hashes(0, 40)
        self.assertEqual([i for i in range(40) if live[i] != sha(reference[i * BLOCK:(i + 1) * BLOCK])], [2, 17, 39])
        self.assertEqual([event[2] for event in self.loader.events if event[0] == "download"], [33])

    def test_writes_after_a_check_and_verifies_the_read_back(self):
        self.device.hashes(4 * BLOCK, 2)
        self.device.write(4 * BLOCK, b"\x11" * BLOCK + b"\x22" * BLOCK)
        data = self.loader.partition_bytes()
        self.assertEqual(data[4 * BLOCK:6 * BLOCK], b"\x11" * BLOCK + b"\x22" * BLOCK)
        self.assertEqual(self.device.seen[5], sha(b"\x22" * BLOCK))

    def test_refuses_to_write_a_block_it_never_checked(self):
        self.device.read(0, BLOCK)
        before = bytes(self.loader.disk)
        with self.assertRaisesRegex(rpc.BlockRpcError, "before writing"):
            self.device.write(0, b"\0" * 2 * BLOCK)
        self.assertEqual(bytes(self.loader.disk), before)
        self.assertEqual(len(self.loader.events), 2)

    def test_a_block_changed_since_the_check_means_nothing_is_written(self):
        self.device.hashes(0, 3)
        self.loader.disk[(PAD + 2 * 8) * 512] ^= 1  # someone else changed block 2
        before = bytes(self.loader.disk)
        with self.assertRaises(rpc.BlockRpcError) as caught:
            self.device.write(0, b"\x33" * 3 * BLOCK)
        self.assertEqual(caught.exception.status, 5)
        self.assertEqual(bytes(self.loader.disk), before)

    def test_blocks_outside_the_partition_are_refused(self):
        for call in (lambda: self.device.read(40 * BLOCK, 1), lambda: self.device.hashes(39 * BLOCK, 2)):
            with self.assertRaises(rpc.BlockRpcError) as caught:
                call()
            self.assertEqual(caught.exception.status, 2)
        self.device.seen[40] = sha(b"")
        before = bytes(self.loader.disk)
        with self.assertRaises(rpc.BlockRpcError) as caught:
            self.device.write(40 * BLOCK, b"\0" * BLOCK)
        self.assertEqual((caught.exception.status, bytes(self.loader.disk)), (2, before))

    def test_a_bad_read_back_is_an_error(self):
        self.loader.drop_writes = True
        self.device.hashes(0, 1)
        with self.assertRaisesRegex(rpc.BlockRpcError, "read back"):
            self.device.write(0, b"\x44" * BLOCK)
        self.assertNotIn(0, self.device.seen)

    def test_large_writes_are_checked_whole_before_the_first_request(self):
        size = 300
        self.loader.partitions["var"] = (PAD, size * 8)
        self.loader.disk = bytearray(self.loader.disk) + bytearray((2 * PAD + size * 8) * 512 - len(self.loader.disk))
        self.device.hashes(0, size)
        self.loader.disk[(PAD + 299 * 8) * 512] ^= 1
        before = bytes(self.loader.disk)
        with self.assertRaises(rpc.BlockRpcError) as caught:
            self.device.write(0, b"\x55" * size * BLOCK)
        self.assertEqual((caught.exception.status, bytes(self.loader.disk)), (5, before))
        self.device.hashes(299 * BLOCK, 1)
        self.device.write(0, b"\x55" * size * BLOCK)
        self.assertEqual(self.loader.partition_bytes(), b"\x55" * size * BLOCK)

    def test_responses_for_another_request_or_with_a_bad_digest_are_refused(self):
        good, nonce_value = rpc.request(1, 1, struct.pack("<I", 0))
        response = self.loader.run(PAD, PART_SECTORS, good)
        with self.assertRaisesRegex(rpc.BlockRpcError, "current request"):
            rpc.decode(response, b"\0" * 16, BLOCK)
        with self.assertRaisesRegex(rpc.BlockRpcError, "SHA-256"):
            rpc.decode(response[:-1] + bytes([response[-1] ^ 1]), nonce_value, BLOCK)
        self.assertEqual(rpc.decode(response, nonce_value, BLOCK), self.loader.partition_bytes()[:BLOCK])

    def test_marker_and_partition_names(self):
        listing = 'Found DFU: [0955:701a] ver=0000, devnum=5, cfg=1, intf=0, path="1-2", alt=3, name="jibo-block-v1"'
        self.assertTrue(rpc.available(listing))
        self.assertFalse(rpc.available(listing.replace("jibo-block-v1", "jibo-file-v1")))
        self.assertTrue(rpc.available({"var", "jibo-block-v1"}))
        self.assertFalse(rpc.available({"var", "jibo-block-var-in"}))
        with self.assertRaises(rpc.BlockRpcError):
            rpc.BlockRpc(self.loader, "emmc-000")


@unittest.skipUnless(EXT4_TOOLS, "ext4 tools are required")
class WriteVarEditTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.work = Path(self.temp.name)
        self.reference, self.edited = self.work / "var.img", self.work / "edited.img"
        make_var(self.reference)
        images.edit_mode(self.reference, self.edited, "int-developer")
        data = self.reference.read_bytes()
        self.loader = FakeLoader(bytearray(data))
        self.loader.partitions["var"] = (0, len(data) // 512)

    def test_marker_missing_falls_back_to_the_whole_var_write(self):
        written = []
        result = blocks.write_var_edit(self.reference, self.edited, self.work, 'name="jibo-file-v1"', self.loader,
                                       lambda image: written.append(image) or "whole", log=lambda line: None)
        self.assertEqual((result, written, self.loader.events), ("whole", [self.edited], []))

    def test_marker_present_writes_only_the_changed_blocks_by_compare_and_write(self):
        result = blocks.write_var_edit(self.reference, self.edited, self.work, {"jibo-block-v1"}, self.loader,
                                       lambda image: self.fail("whole write"), log=lambda line: None)
        self.assertEqual(result["status"], "verified")
        self.assertEqual(bytes(self.loader.disk), self.edited.read_bytes())
        written = sum(event[4] for event in self.loader.events if event[0] == "download" and event[3] == 2)
        # one more than the changed blocks: the superblock goes twice, first marked unclean
        self.assertEqual(written, len(blocks.changed_blocks(self.reference, self.edited)) + 1)

    def test_a_live_mismatch_stops_before_any_write(self):
        self.loader.disk[1024 + 100] ^= 1  # the superblock is a guard block
        with self.assertRaisesRegex(blocks.BlockError, "nothing"):
            blocks.write_var_edit(self.reference, self.edited, self.work, {"jibo-block-v1"}, self.loader,
                                  lambda image: None, log=lambda line: None)
        self.assertNotIn(2, [event[3] for event in self.loader.events if event[0] == "download"])


if __name__ == "__main__":
    unittest.main()
