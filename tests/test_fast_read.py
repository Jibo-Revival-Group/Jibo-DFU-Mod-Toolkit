"""The fast read and write (firmware/fast-read.patch): the loader's C stream code, compiled for the host
from the patch, against an independent Python model, chunk for chunk; and jibo_fast_read over a fake
libusb whose device is that model or the C code itself.
cd tests && PYTHONPATH=.. python3 -m unittest test_fast_read"""
import ctypes
import io
import hashlib
import shutil
import struct
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import jibo_dfu_bounded as bounded
import jibo_dfu_libusb as dfu_libusb
import jibo_dfu_pipeline as pipeline
import jibo_fast_read as fast
from test_dfu_libusb import FakeLibusb

ROOT = Path(__file__).resolve().parents[1]
STUBS = Path(__file__).resolve().parent / "fakes/block_rpc_c"
HOST_CC = shutil.which("cc") or shutil.which("gcc")
SECTORS = 4096                      # a 2 MiB disk
NO_FAIL = 2 ** 64 - 1
# GPT-like table: (name, start, size). var is 5 whole chunks plus 10 sectors.
TABLE = [("boot", 34, 100), ("recovery", 140, 50), ("var", 200, 1290), ("skills", 1500, 2000), ("services", 3600, 400)]


def make_disk():
    disk = bytearray(SECTORS * 512)
    for sector in range(SECTORS):
        if (sector // 256) % 2 == 0 or sector % 7 == 0:   # zero chunks only where a whole chunk is clear
            disk[sector * 512:(sector + 1) * 512] = bytes((sector + i) % 251 + 1 for i in range(512))
    var_start = TABLE[2][1]
    disk[(var_start + 256) * 512:(var_start + 512) * 512] = bytes(256 * 512)   # var chunk 1 is all zero
    return disk


def header(kind, tag, length, offset, status=0, sha=bytes(32)):
    return fast.HEADER.pack(fast.HEADER_MAGIC, kind, status, tag, length, offset, sha)


class Model:
    """jibo_fast_read.c written again in Python: the same checks, chunks and trailer."""

    def __init__(self, disk, table, fail_sector=None):
        self.disk, self.table, self.fail_sector = disk, table, fail_sector
        self.chunks, self.writing, self.poisoned = [], None, False

    def partition(self, label):
        lba = len(self.disk) // 512
        found = [entry for entry in self.table if entry[0] == label]
        if len(found) != 1 or lba < 67:
            return None
        _name, start, size = found[0]
        if not size or start < 34 or start > lba or size > lba - start or start + size > lba - 33:
            return None
        for other in self.table:
            if other is not found[0] and (not other[2] or other[1] > lba or other[2] > lba - other[1] or
                                          (start < other[1] + other[2] and other[1] < start + size)):
                return None
        return start, size

    def start(self, request):
        tag = struct.unpack_from("<I", request, 8)[0] if len(request) >= 12 else 0
        self.chunks, self.writing = [], None
        write = request[:8] == fast.WRITE_REQUEST_MAGIC

        def error(status, at=0):
            self.chunks.append(header(fast.ERROR, tag, 0, at, status))

        if len(request) != 64 or request[:8] not in (fast.REQUEST_MAGIC, fast.WRITE_REQUEST_MAGIC) or \
                request[12:16] != bytes(4) or request[49:] != bytes(15) or 0 not in request[16:32] or \
                request[48] > (16 if write else 0):
            return error(1)
        label = request[16:32].split(b"\0", 1)[0].decode("latin-1")
        start, count = struct.unpack_from("<QQ", request, 32)
        found = self.partition(label) if label in (fast.WRITE_PARTITIONS if write else fast.PARTITIONS) else None
        if not found:
            return error(6)
        base, size = found
        if not count or start >= size or count > size - start:
            return error(2)
        if write:
            if self.poisoned:
                return error(8)
            self.writing = {"tag": tag, "base": base, "next": start, "end": start + count,
                            "digest": hashlib.sha256(), "size": (request[48] or 1) * fast.CHUNK}
            self.chunks.append(header(fast.READY, tag, 0, start * 512))
            return
        digest, sector = hashlib.sha256(), start
        while sector < start + count:
            n = min(start + count - sector, fast.CHUNK // 512)
            if self.fail_sector is not None and base + sector <= self.fail_sector < base + sector + n:
                return error(7, sector * 512)
            data = bytes(self.disk[(base + sector) * 512:(base + sector + n) * 512])
            digest.update(data)
            if any(data):
                self.chunks.append(header(fast.DATA, tag, len(data), sector * 512) + data)
            else:
                self.chunks.append(header(fast.ZERO, tag, len(data), sector * 512))
            sector += n
        self.chunks.append(header(fast.END, tag, 0, sector * 512, sha=digest.digest()))

    def write(self, chunk):
        w = self.writing
        if not w:
            return
        n = min(w["end"] - w["next"], w["size"] // 512)
        fields = fast.HEADER.unpack_from(chunk) if len(chunk) >= 64 else None
        if len(chunk) != 64 + w["size"] or fields[0] != fast.WRITE_HEADER_MAGIC or fields[3] != w["tag"] or \
                fields[4] != n * 512 or fields[5] != w["next"] * 512:
            self.writing = None
            return self.chunks.append(header(fast.ERROR, w["tag"], 0, w["next"] * 512, 9))
        data = chunk[64:64 + n * 512]
        w["digest"].update(data)
        at = w["base"] + w["next"]
        if self.fail_sector is not None and at <= self.fail_sector < at + n:
            self.writing, self.poisoned = None, True
            return self.chunks.append(header(fast.ERROR, w["tag"], 0, w["next"] * 512, 7))
        self.disk[at * 512:(at + n) * 512] = data
        w["next"] += n
        if w["next"] == w["end"]:
            self.writing = None
            self.chunks.append(header(fast.END, w["tag"], 0, w["next"] * 512, sha=w["digest"].digest()))

    def next(self):
        return self.chunks.pop(0) if self.chunks else None


def write_chunk(tag, offset, data, length=None, size=fast.CHUNK):
    """A write chunk as the host sends it: header, data, zero padding to the full size."""
    head = fast.HEADER.pack(fast.WRITE_HEADER_MAGIC, fast.DATA, 0, tag, len(data) if length is None else length,
                            offset, bytes(32))
    return head + data + bytes(size - len(data))


class Gadget:
    """The loader's USB side too (f_jibo_fast_read.c), packet by packet. fault(packets) damages one write chunk's packets."""

    def __init__(self, directory, disk, fault, fail_sector=None):
        self.stream = CRunner(directory, disk, TABLE, fail_sector)
        patch_text = (ROOT / "firmware/fast-read.patch").read_text()
        body = patch_text.split("+++ b/drivers/usb/gadget/f_jibo_fast_read.c\n", 1)[1].split("\ndiff --git", 1)[0]
        text = "\n".join(line[1:] for line in body.splitlines()[1:]) + "\n"
        for name in ("malloc.h", "mmc.h", "linux/usb/ch9.h", "linux/usb/gadget.h", "linux/usb/composite.h"):
            text = text.replace("#include <{}>\n".format(name), "")
        (Path(directory) / "f_jibo_fast_read.c").write_text(text)
        library = Path(directory) / "gadget.so"
        subprocess.run([HOST_CC, "-shared", "-fPIC", "-O1", "-w", "-I", str(STUBS), "-I", str(directory), "-o", str(library),
                        str(STUBS / "fast_write_gadget.c"), str(Path(directory) / "jibo_fast_read.c")],
                       check=True, capture_output=True)
        self.lib, self.disk = ctypes.CDLL(str(library)), self.stream.disk
        self.lib.harness_init(*self.stream.callbacks, self.disk, ctypes.c_ulonglong(len(disk) // 512),
                              ctypes.c_ulonglong(NO_FAIL if fail_sector is None else fail_sector))
        for name, start, size in TABLE:
            self.lib.harness_partition(name.encode(), ctypes.c_ulonglong(start), ctypes.c_ulonglong(size))
        assert not self.lib.gadget_begin()
        self.fault, self.chunks, self.starts = fault, 0, 0
        self.buffer = ctypes.create_string_buffer(fast.HEADER.size + fast.CHUNK)

    def start(self, request):
        self.starts += 1
        self.packets([request])

    def write(self, chunk):
        packets = [chunk[at:at + 512] for at in range(0, len(chunk), 512)]
        self.chunks += 1
        self.packets(self.fault(packets) if self.chunks == 3 else packets)

    def packets(self, packets):
        for packet in packets:
            assert self.lib.gadget_out(packet, len(packet)), "Jibo stopped taking data"

    def next(self):
        length = self.lib.gadget_in(self.buffer)
        return self.buffer.raw[:length] if length else None


class CRunner:
    """drivers/dfu/jibo_fast_read.c taken straight out of firmware/fast-read.patch, built for the host."""

    def __init__(self, directory, disk, table, fail_sector=None):
        patch_text = (ROOT / "firmware/fast-read.patch").read_text()
        for name in ("drivers/dfu/jibo_fast_read.c", "include/jibo_fast_read.h"):
            body = patch_text.split("+++ b/" + name + "\n", 1)[1].split("\ndiff --git", 1)[0]
            lines = body.splitlines()[1:]  # the @@ line
            (Path(directory) / Path(name).name).write_text("\n".join(line[1:] for line in lines) + "\n")
        library = Path(directory) / "fast_read.so"
        subprocess.run([HOST_CC, "-shared", "-fPIC", "-O1", "-Wall", "-Werror", "-I", str(STUBS), "-I", str(directory),
                        "-o", str(library), str(STUBS / "fast_read_harness.c"),
                        str(Path(directory) / "jibo_fast_read.c")], check=True, capture_output=True)
        self.lib = ctypes.CDLL(str(library))
        self.hash = None

        def starts():
            self.hash = hashlib.sha256()

        def update(data, length):
            self.hash.update(ctypes.string_at(data, length))

        def finish(out):
            ctypes.memmove(out, self.hash.digest(), 32)

        self.callbacks = (ctypes.CFUNCTYPE(None)(starts),
                          ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_uint)(update),
                          ctypes.CFUNCTYPE(None, ctypes.c_void_p)(finish))
        self.disk = (ctypes.c_uint8 * len(disk)).from_buffer_copy(disk)
        self.lib.harness_init(*self.callbacks, self.disk, ctypes.c_ulonglong(len(disk) // 512),
                              ctypes.c_ulonglong(NO_FAIL if fail_sector is None else fail_sector))
        for name, start, size in table:
            self.lib.harness_partition(name.encode(), ctypes.c_ulonglong(start), ctypes.c_ulonglong(size))
        # 64-byte aligned, like the loader's DMA buffers; two of them, used in turn like the loader's.
        self.raw = ctypes.create_string_buffer(2 * (fast.HEADER.size + fast.CHUNK) + 64)
        first = ctypes.addressof(self.raw) + (-ctypes.addressof(self.raw)) % 64
        self.buffers, self.turn = [first, first + fast.HEADER.size + fast.CHUNK], 0

    def start(self, request):
        self.lib.harness_start(request, ctypes.c_uint(len(request)))

    def next(self):
        buffer = self.buffers[self.turn % 2]
        length = self.lib.harness_next(ctypes.c_void_p(buffer))
        if not length:
            return None
        self.turn += 1
        return ctypes.string_at(buffer, length)

    def write(self, chunk):
        buffer = ctypes.create_string_buffer(chunk, len(chunk))
        self.lib.harness_write(buffer, ctypes.c_uint(len(chunk)))


def vectors():
    req = lambda name, start, count, tag: fast.request(name, start, count, tag)
    good = req("var", 0, 1290, 1)
    return [
        ("whole var", good),
        ("var middle", req("var", 100, 700, 2)),
        ("one sector", req("var", 1289, 1, 3)),
        ("skills", req("skills", 0, 2000, 4)),
        ("recovery", req("recovery", 0, 50, 12)),
        ("past the end", req("var", 1289, 2, 5)),
        ("start past the end", req("var", 1290, 1, 6)),
        ("zero count", req("var", 0, 0, 7)),
        ("huge count", req("var", 1, 2 ** 64 - 1, 8)),
        ("not allow-listed", req("boot", 0, 1, 9)),
        ("missing", req("rootfsA", 0, 1, 10)),
        ("raw emmc name", req("emmc-000", 0, 1, 11)),
        ("bad magic", b"JIBOFR2\0" + good[8:]),
        ("short", good[:63]),
        ("long", good + b"\0"),
        ("reserved field", good[:12] + b"\1\0\0\0" + good[16:]),
        ("reserved tail", good[:63] + b"\1"),
        ("read with write units", fast.request("var", 0, 1290, 13, units=2)),
        ("unterminated name", good[:16] + b"varvarvarvarvarv" + good[32:]),
        ("name with suffix", good[:16] + b"var\0x" + bytes(11) + good[32:]),
        ("empty", b""),
    ]


def drain(loader, request):
    loader.start(request)
    return drain_more(loader)


def drain_more(loader):
    chunks = []
    while True:
        chunk = loader.next()
        if chunk is None:
            return chunks
        chunks.append(chunk)


@unittest.skipUnless(HOST_CC, "a host C compiler is required")
class LoaderCodeMatchesTheModelTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)

    def runner(self, table=TABLE, fail_sector=None):
        directory = Path(self.temp.name) / str(len(list(Path(self.temp.name).iterdir())))
        directory.mkdir()
        return CRunner(directory, make_disk(), table, fail_sector)

    def test_every_vector_streams_byte_for_byte_like_the_model(self):
        runner, model = self.runner(), Model(make_disk(), TABLE)
        for label, request in vectors():
            with self.subTest(label):
                self.assertEqual(drain(runner, request), drain(model, request))

    def test_chunks_zero_runs_and_trailer(self):
        disk = make_disk()
        chunks = drain(self.runner(), fast.request("var", 0, 1290, 77))
        kinds = [fast.HEADER.unpack_from(chunk)[1] for chunk in chunks]
        self.assertEqual(kinds, [fast.DATA, fast.ZERO, fast.DATA, fast.DATA, fast.DATA, fast.DATA, fast.END])
        self.assertEqual(len(chunks[1]), 64)
        self.assertEqual(len(chunks[5]), 64 + 10 * 512)
        whole = bytes(disk[200 * 512:(200 + 1290) * 512])
        self.assertEqual(fast.HEADER.unpack_from(chunks[-1])[6], hashlib.sha256(whole).digest())
        self.assertTrue(all(fast.HEADER.unpack_from(chunk)[3] == 77 for chunk in chunks))

    def test_partition_table_problems_are_refused(self):
        bad_tables = {
            "duplicate name": TABLE + [("var", 3000, 10)],
            "overlap": TABLE + [("other", 1400, 200)],
            "past the usable end": [("var", 4000, 70)],
            "inside the primary GPT": [("var", 20, 100)],
        }
        for label, table in bad_tables.items():
            with self.subTest(label):
                request = fast.request("var", 0, 1, 5)
                chunks = drain(self.runner(table), request)
                self.assertEqual(chunks, drain(Model(make_disk(), table), request))
                self.assertEqual(fast.HEADER.unpack_from(chunks[0])[1:3], (fast.ERROR, 6))

    def test_read_errors_stop_the_stream_with_an_error_chunk(self):
        request = fast.request("var", 0, 1290, 3)
        chunks = drain(self.runner(fail_sector=200 + 600), request)
        self.assertEqual(chunks, drain(Model(make_disk(), TABLE, fail_sector=800), request))
        self.assertEqual(fast.HEADER.unpack_from(chunks[-1])[1:3], (fast.ERROR, 7))
        self.assertEqual(fast.HEADER.unpack_from(chunks[-1])[5], 512 * 512)

    def test_writes_match_the_model_and_land_on_the_disk(self):
        new = bytes((i * 13 + 5) % 256 for i in range(1290 * 512))
        cases = [("whole var", "var", 0, 1290), ("var middle", "var", 100, 700), ("one sector", "var", 1289, 1),
                 ("skills", "skills", 0, 2000)]
        for (label, name, start, count), units in [(case, units) for case in cases for units in (0, 3)]:
            with self.subTest(label, units=units):
                runner, model = self.runner(), Model(make_disk(), TABLE)
                request = fast.request(name, start, count, 41, fast.WRITE_REQUEST_MAGIC, units)
                data = (new * 2)[:count * 512]
                size = (units or 1) * fast.CHUNK
                got = {}
                for device in (runner, model):
                    chunks = drain(device, request)
                    for at in range(0, count * 512, size):
                        device.write(write_chunk(41, start * 512 + at, data[at:at + size], size=size))
                        chunks += drain_more(device)
                    got[device] = chunks
                self.assertEqual(got[runner], got[model])
                self.assertEqual([fast.HEADER.unpack_from(c)[1] for c in got[runner]], [fast.READY, fast.END])
                self.assertEqual(fast.HEADER.unpack_from(got[runner][-1])[6], hashlib.sha256(data).digest())
                self.assertEqual(bytes(runner.disk), bytes(model.disk))
                base = dict((n, s) for n, s, _ in TABLE)[name] + start
                self.assertEqual(bytes(runner.disk)[base * 512:(base + count) * 512], data)

    def test_write_requests_and_chunks_that_are_refused(self):
        req = lambda name, start, count: fast.request(name, start, count, 7, fast.WRITE_REQUEST_MAGIC)
        for label, request in [("recovery is read-only", req("recovery", 0, 1)), ("missing", req("rootfsA", 0, 1)),
                               ("units over 16", fast.request("var", 0, 1, 7, fast.WRITE_REQUEST_MAGIC, 17)),
                               ("past the end", req("var", 1289, 2)), ("boot", req("boot", 0, 1))]:
            with self.subTest(label):
                self.assertEqual(drain(self.runner(), request), drain(Model(make_disk(), TABLE), request))
        good = bytes(range(256)) * 512
        bad_chunks = {
            "wrong tag": write_chunk(8, 0, good),
            "wrong offset": write_chunk(7, 512, good),
            "wrong length": write_chunk(7, 0, good, length=512),
            "short transfer": write_chunk(7, 0, good)[:-64],
            "not a chunk": fast.request("var", 0, 1, 7) + bytes(fast.CHUNK),
        }
        for label, chunk in bad_chunks.items():
            with self.subTest(label):
                runner, model = self.runner(), Model(make_disk(), TABLE)
                got = []
                for device in (runner, model):
                    chunks = drain(device, req("var", 0, 1290))
                    device.write(chunk)
                    device.write(write_chunk(7, 0, good))     # ignored: the stream already failed
                    got.append(chunks + drain_more(device))
                self.assertEqual(got[0], got[1])
                self.assertEqual(fast.HEADER.unpack_from(got[0][-1])[1:3], (fast.ERROR, 9))
                self.assertEqual(bytes(runner.disk), bytes(make_disk()))

    def test_a_failed_write_poisons_later_writes_but_not_reads(self):
        runner, model = self.runner(fail_sector=200 + 300), Model(make_disk(), TABLE, fail_sector=500)
        data = bytes(range(256)) * 512
        for device in (runner, model):
            device.chunks_seen = drain(device, fast.request("var", 0, 1290, 3, fast.WRITE_REQUEST_MAGIC))
            for at in range(0, 3 * fast.CHUNK, fast.CHUNK):
                device.write(write_chunk(3, at, data))
            device.chunks_seen += drain_more(device)
            device.chunks_seen += drain(device, fast.request("var", 0, 1, 4, fast.WRITE_REQUEST_MAGIC))
            device.chunks_seen += drain(device, fast.request("var", 0, 1, 5))
        self.assertEqual(runner.chunks_seen, model.chunks_seen)
        kinds = [fast.HEADER.unpack_from(c)[1:3] for c in runner.chunks_seen]
        self.assertEqual(kinds, [(fast.READY, 0), (fast.ERROR, 7), (fast.ERROR, 8), (fast.DATA, 0), (fast.END, 0)])
        self.assertEqual(bytes(runner.disk), bytes(model.disk))

    def test_a_new_request_replaces_the_stream(self):
        runner = self.runner()
        runner.start(fast.request("var", 0, 1290, 1))
        runner.next()
        self.assertEqual(drain(runner, fast.request("var", 0, 1, 2)), drain(Model(make_disk(), TABLE),
                                                                           fast.request("var", 0, 1, 2)))


# -- The host side over a fake libusb --------------------------------------------------------------

def descriptors(with_fast_read=True):
    device = struct.pack("<BBHBBBBHHHBBBB", 18, 1, 0x200, 0, 0, 0, 64, bounded.VID, bounded.PID, 0, 1, 2, 3, 1)
    dfu = bytes([9, 4, 0, 0, 0, 0xFE, 1, 2, 4])
    vendor = bytes([9, 4, 1, 0, 2, 0xFF, 0x4A, 0x46, 5]) + bytes([7, 5, 0x81, 2, 0, 2, 0]) + \
        bytes([7, 5, 0x01, 2, 0, 2, 0])
    body = dfu + (vendor if with_fast_read else b"")
    config = struct.pack("<BBHBBBBB", 9, 2, 9 + len(body), 2 if with_fast_read else 1, 1, 0, 0x80, 50) + body
    return device + config


class FastReadLibusb(FakeLibusb):
    """Bulk OUT requests go to loader.start, every bulk IN gets loader.next(); faults are injected per chunk."""

    def __init__(self, loader, with_fast_read=True, before=(), mangle=None, **options):
        super().__init__(None, **options)
        self.loader, self.raw = loader, descriptors(with_fast_read)
        self.before = list(before)       # chunks Jibo still had queued from an earlier stream
        self.mangle = mangle or (lambda index, chunk: (0, chunk))
        self.index, self.requests = 0, []

    def libusb_control_transfer(self, _handle, request_type, request, value, _index, buffer, length, _timeout):
        response = (self.raw[:18] if value >> 8 == 1 else self.raw[18:])[:length]
        ctypes.memmove(buffer, response, len(response))
        return len(response)

    def libusb_handle_events_timeout_completed(self, _context, _timeout, _completed):
        if self.cancelled:
            transfer = self.cancelled.pop(0)
        elif self.queue:
            transfer = self.queue.pop(0)
            assert transfer.type == dfu_libusb._LIBUSB_TRANSFER_TYPE_BULK
            if transfer.endpoint == 0x01:
                data = ctypes.string_at(transfer.buffer, transfer.length)
                self.requests.append(data)
                (self.loader.start if len(data) == 64 else self.loader.write)(data)
                transfer.status, transfer.actual_length = 0, transfer.length
            else:
                assert transfer.endpoint == 0x81
                chunk = self.before.pop(0) if self.before else self.loader.next()
                status = 2      # LIBUSB_TRANSFER_TIMED_OUT: Jibo had nothing to send
                if chunk is not None:
                    status, chunk = self.mangle(self.index, chunk)
                    self.index += 1
                    if len(chunk) > transfer.length:
                        status, chunk = 6, chunk[:transfer.length]
                    ctypes.memmove(transfer.buffer, chunk, len(chunk))
                transfer.status, transfer.actual_length = status, len(chunk or b"")
        else:
            return 0
        transfer.callback(ctypes.addressof(transfer))
        return 0


class Sink:
    def __init__(self):
        self.calls, self.image = [], bytearray()

    def __call__(self, kind, offset, value):
        self.calls.append((kind, offset, value if kind == "zero" else len(value)))
        data = bytes(value) if kind == "zero" else value
        self.image[offset:offset + len(data)] = data


class HostTests(unittest.TestCase):
    def read(self, lib, name="var", start=0, count=1290, progress=None):
        sink = Sink()
        with patch.object(dfu_libusb, "_load", return_value=lib):
            digest = fast.read_partition("1-1", name, start, count, sink, progress)
        return digest, sink

    def expected(self, start=0, count=1290):
        disk = make_disk()
        return bytes(disk[(200 + start) * 512:(200 + start + count) * 512])

    def test_available_reads_the_listing_names_and_descriptors(self):
        self.assertTrue(fast.available('Found DFU: [0955:701a] alt=3, name="jibo-fast-read-v1", serial="x"'))
        self.assertFalse(fast.available('Found DFU: [0955:701a] alt=3, name="jibo-block-v1", serial="x"'))
        self.assertTrue(fast.available({"var", "jibo-fast-read-v1"}))
        self.assertFalse(fast.available(["var"]))
        self.assertTrue(fast.available(descriptors()))
        self.assertFalse(fast.available(descriptors(with_fast_read=False)))
        self.assertFalse(fast.available(descriptors()[:-3]))
        self.assertEqual(fast._interface(descriptors()), (1, 0x81, 0x01))

    def test_streams_in_order_with_zero_runs_and_checks_the_sha256(self):
        lib = FastReadLibusb(Model(make_disk(), TABLE))
        seen = []
        digest, sink = self.read(lib, progress=seen.append)
        whole = self.expected()
        self.assertEqual(digest, hashlib.sha256(whole).hexdigest())
        self.assertEqual(bytes(sink.image), whole)
        self.assertEqual([call[:2] for call in sink.calls],
                         [("data", 0), ("zero", 131072), ("data", 262144), ("data", 393216), ("data", 524288),
                          ("data", 655360)])
        self.assertEqual(sink.calls[1][2], 131072)
        self.assertEqual(seen[-1], len(whole))
        self.assertEqual(lib.max_outstanding, fast.DEPTH)
        self.assertEqual(lib.calls[-3:], [("release", 1), "close", "exit"])
        self.assertIn(("claim", 1), lib.calls)
        self.assertTrue(lib.idle())

    def test_offsets_are_from_the_partition_start(self):
        digest, sink = self.read(FastReadLibusb(Model(make_disk(), TABLE)), start=10, count=10)
        self.assertEqual(sink.calls, [("data", 10 * 512, 10 * 512)])
        self.assertEqual(digest, hashlib.sha256(self.expected(10, 10)).hexdigest())

    @unittest.skipUnless(HOST_CC, "a host C compiler is required")
    def test_the_loaders_own_code_as_the_device(self):
        with tempfile.TemporaryDirectory() as temp:
            lib = FastReadLibusb(CRunner(temp, make_disk(), TABLE))
            digest, sink = self.read(lib)
        self.assertEqual(bytes(sink.image), self.expected())
        self.assertEqual(digest, hashlib.sha256(self.expected()).hexdigest())

    def test_a_sha256_mismatch_raises(self):
        def corrupt_trailer(index, chunk):
            if fast.HEADER.unpack_from(chunk)[1] == fast.END:
                chunk = chunk[:24] + bytes(32) + chunk[56:]
            return 0, chunk
        with self.assertRaisesRegex(fast.FastReadError, "SHA-256 mismatch"):
            self.read(FastReadLibusb(Model(make_disk(), TABLE), mangle=corrupt_trailer))

    def test_data_changed_in_flight_raises(self):
        def flip(index, chunk):
            return 0, chunk[:-1] + bytes([chunk[-1] ^ 1]) if index == 2 else chunk
        with self.assertRaisesRegex(fast.FastReadError, "SHA-256 mismatch"):
            self.read(FastReadLibusb(Model(make_disk(), TABLE), mangle=flip))

    def test_short_dropped_and_stalled_transfers_raise(self):
        faults = {
            "short": lambda index, chunk: (0, chunk[:-512] if index == 2 else chunk),
            "dropped": lambda index, chunk: (0, b"") if index == 2 else (0, chunk),
            "stall": lambda index, chunk: (4 if index == 2 else 0, chunk),
            "overflow": lambda index, chunk: (0, chunk + bytes(fast.CHUNK) if index == 2 else chunk),
        }
        for label, mangle in faults.items():
            with self.subTest(label):
                lib = FastReadLibusb(Model(make_disk(), TABLE), mangle=mangle)
                with self.assertRaises(fast.FastReadError) as caught:
                    self.read(lib)
                self.assertNotIsInstance(caught.exception, fast.FastReadUnavailable)
                self.assertTrue(lib.idle())

    def test_a_missing_chunk_or_end_raises(self):
        model = Model(make_disk(), TABLE)
        original = model.start

        def start(request):
            original(request)
            del model.chunks[2]
        model.start = start
        with self.assertRaisesRegex(fast.FastReadError, "skipped"):
            self.read(FastReadLibusb(model))

        model = Model(make_disk(), TABLE)
        model.start = lambda request, original=model.start: (original(request), model.chunks.pop())
        with self.assertRaises(fast.FastReadError):
            self.read(FastReadLibusb(model))

    def test_leftover_chunks_of_an_abandoned_stream_are_skipped(self):
        old = Model(make_disk(), TABLE)
        old.start(fast.request("var", 0, 1290, 999))
        lib = FastReadLibusb(Model(make_disk(), TABLE), before=[old.next(), old.next()[:100], b"garbage"])
        digest, sink = self.read(lib)
        self.assertEqual(bytes(sink.image), self.expected())
        self.assertEqual(digest, hashlib.sha256(self.expected()).hexdigest())

    def test_loader_errors(self):
        with self.assertRaisesRegex(fast.FastReadError, "outside the partition") as caught:
            self.read(FastReadLibusb(Model(make_disk(), TABLE)), count=1291)
        self.assertNotIsInstance(caught.exception, fast.FastReadUnavailable)
        with self.assertRaisesRegex(fast.FastReadError, "storage reported"):
            self.read(FastReadLibusb(Model(make_disk(), TABLE, fail_sector=800)))
        with self.assertRaises(fast.FastReadUnavailable):
            self.read(FastReadLibusb(Model(make_disk(), TABLE)), name="rootfsA")

    def test_fallbacks_raise_unavailable_before_touching_the_sink(self):
        sink = Sink()
        cases = {
            "not allow-listed": lambda: fast.read_partition("1-1", "boot", 0, 1, sink),
            "raw emmc": lambda: fast.read_partition("1-1", "emmc-000", 0, 1, sink),
        }
        with patch.object(dfu_libusb, "_load", side_effect=pipeline.DfuTransferError("no libusb")):
            cases["no libusb"] = lambda: fast.read_partition("1-1", "var", 0, 1, sink)
            for label, call in cases.items():
                with self.subTest(label), self.assertRaises(fast.FastReadUnavailable):
                    call()
        for label, lib in {"old loader": FastReadLibusb(Model(make_disk(), TABLE), with_fast_read=False),
                           "no device": FastReadLibusb(Model(make_disk(), TABLE), present=False),
                           "claim refused": FastReadLibusb(Model(make_disk(), TABLE), claim_rc=-3),
                           "Jibo never answers": FastReadLibusb(Model(make_disk(), TABLE),
                                                                mangle=lambda i, c: (2, b""))}.items():
            with self.subTest(label), self.assertRaises(fast.FastReadUnavailable):
                self.read(lib)
            self.assertTrue(lib.idle() or label == "no device")
        self.assertEqual(sink.calls, [])
        with self.assertRaises(ValueError):
            fast.read_partition("1-1", "var", 0, 0, sink)

    def write(self, lib, name="var", start=0, data=None):
        data = bytes((i * 7 + 3) % 256 for i in range(1290 * 512)) if data is None else data
        seen = []
        with patch.object(dfu_libusb, "_load", return_value=lib):
            digest = fast.write_partition("1-1", name, start, len(data) // 512, io.BytesIO(data), seen.append)
        return digest, data, seen

    def test_write_sends_full_chunks_and_checks_the_sha256(self):
        loaders = (("model", lambda temp: Model(make_disk(), TABLE)),
                   ("loader code", lambda temp: CRunner(temp, make_disk(), TABLE)))
        for (label, loader), units in [(l, u) for l in loaders for u in (0, fast.WRITE_UNITS)]:
            with self.subTest(label, units=units), tempfile.TemporaryDirectory() as temp, \
                    patch.object(fast, "WRITE_UNITS", units):
                device = loader(temp)
                lib = FastReadLibusb(device)
                digest, data, seen = self.write(lib)
                self.assertEqual(digest, hashlib.sha256(data).hexdigest())
                self.assertEqual(bytes(device.disk)[200 * 512:1490 * 512], data)
                self.assertEqual(seen[-1], len(data))
                self.assertEqual({len(r) for r in lib.requests[1:]}, {64 + (units or 1) * fast.CHUNK})
                self.assertTrue(lib.idle())

    @unittest.skipUnless(HOST_CC, "a host C compiler is required")
    def test_a_damaged_write_is_sent_again_and_lands_whole(self):
        faults = {"packet lost": lambda p: p[:9] + p[10:], "end lost": lambda p: p[:-1], "cut in two": lambda p: p[:9] + [b"x"] + p[9:],
                  "header damaged": lambda p: [bytes(512)] + p[1:], "chunk lost": lambda p: []}
        data = bytes((i * 7 + 3) % 256 for i in range(1290 * 512))
        for label, fault in faults.items():
            with self.subTest(label), tempfile.TemporaryDirectory() as temp, patch.object(fast, "WRITE_UNITS", 0), \
                    patch("builtins.print"):
                gadget = Gadget(temp, make_disk(), fault)
                digest, _data, _seen = self.write(FastReadLibusb(gadget), data=data)
                self.assertEqual(digest, hashlib.sha256(data).hexdigest())
                expected = make_disk()
                expected[200 * 512:1490 * 512] = data
                self.assertEqual(bytes(gadget.disk), bytes(expected))  # nothing outside the range either
                self.assertGreater(gadget.starts, 1)

    @unittest.skipUnless(HOST_CC, "a host C compiler is required")
    def test_an_emmc_error_is_not_written_over_and_reports_the_first_error(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(fast, "WRITE_UNITS", 0), patch("builtins.print"):
            with self.assertRaisesRegex(fast.FastReadError, "storage reported"):
                self.write(FastReadLibusb(Gadget(temp, make_disk(), lambda p: p, fail_sector=800)))

    def test_write_failures(self):
        old = Model(make_disk(), TABLE)
        old.start = lambda request, start=old.start: start(b"JIBOXX1\0" + request[8:])  # a loader without writes
        for label, lib in {"old loader": FastReadLibusb(old),
                           "recovery": None,
                           "no interface": FastReadLibusb(Model(make_disk(), TABLE), with_fast_read=False)}.items():
            with self.subTest(label), self.assertRaises(fast.FastReadUnavailable):
                if lib is None:
                    fast.write_partition("1-1", "recovery", 0, 1, io.BytesIO(bytes(512)))
                else:
                    self.write(lib)
        with self.assertRaisesRegex(fast.FastReadError, "write error") as caught:
            self.write(FastReadLibusb(Model(make_disk(), TABLE, fail_sector=800)))
        self.assertNotIsInstance(caught.exception, fast.FastReadUnavailable)
        with self.assertRaisesRegex(fast.FastReadError, "source ended"):
            with patch.object(dfu_libusb, "_load", return_value=FastReadLibusb(Model(make_disk(), TABLE))):
                fast.write_partition("1-1", "var", 0, 10, io.BytesIO(bytes(512)))

        def corrupt_end(index, chunk):
            if fast.HEADER.unpack_from(chunk)[1] == fast.END:
                chunk = chunk[:24] + bytes(32) + chunk[56:]
            return 0, chunk
        with self.assertRaisesRegex(fast.FastReadError, "SHA-256 mismatch"):
            self.write(FastReadLibusb(Model(make_disk(), TABLE), mangle=corrupt_end))

    def test_wire_sizes(self):
        self.assertEqual(fast.REQUEST.size, 64)
        self.assertEqual(fast.HEADER.size, 64)
        # Every chunk ends in a short packet, so each lands in its own transfer.
        self.assertTrue(all((fast.HEADER.size + n * 512) % 512 for n in range(fast.CHUNK // 512 + 1)))


if __name__ == "__main__":
    unittest.main()
