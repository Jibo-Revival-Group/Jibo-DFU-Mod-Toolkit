import hashlib
import io
import os
import random
import struct
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import jibo_j5b as j5b  # noqa: E402

B = j5b.BLOCK


def image(size, zero_runs, seed=1):
    """Random bytes with the given (start, length) ranges empty."""
    data = bytearray(random.Random(seed).randbytes(size))
    for start, length in zero_runs:
        data[start:start + length] = bytes(length)
    return bytes(data)


def fake_fast_read(data, sink, step=3 * B):
    """Like jibo_fast_read.read_partition: empty 4 KiB blocks found on the robot arrive as 'zero' records."""
    for offset in range(0, len(data), step):
        chunk = data[offset:offset + step]
        if not any(chunk):
            sink("zero", offset, len(chunk))
        else:
            sink("data", offset, chunk)
    return hashlib.sha256(data).hexdigest()


class J5bTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.parts = {
            "zeros-everywhere": image(40 * B + 1000, [(0, 5 * B), (12 * B, 9 * B + 7), (30 * B, 10 * B + 1000)]),
            "all-empty": bytes(64 * B),
            "no-empty": image(33 * B, []),
            "odd": image(7 * B + 513, [(B, 2 * B)]),
            "tiny-odd-empty": bytes(300),
            "big": image(5 << 20, [(1 << 20, 2 << 20)], seed=2),
        }

    def write(self, feed="dfu", chunk=12345):
        writer = j5b.Writer(self.dir / "b.j5b", {"device_tag": "serial-sha256:" + "a" * 64})
        for name, data in self.parts.items():
            sink = writer.begin(name, len(data))
            if feed == "dfu":
                for offset in range(0, len(data), chunk):
                    sink("data", offset, data[offset:offset + chunk])
            else:
                self.assertEqual(fake_fast_read(data, sink), hashlib.sha256(data).hexdigest())
            self.assertEqual(writer.end(), hashlib.sha256(data).hexdigest())
        return writer.finish(robot_name="Test-Robot-Name")

    def test_round_trip_is_byte_identical_from_dfu_chunks_and_the_fast_reader(self):
        for feed in ("dfu", "fast"):
            path = self.write(feed)
            self.assertFalse(Path(str(path) + ".part").exists())
            reader = j5b.Reader(path)
            self.assertEqual(reader.metadata["device_tag"], "serial-sha256:" + "a" * 64)
            self.assertEqual(reader.index["robot_name"], "Test-Robot-Name")
            for name, data in self.parts.items():
                out = self.dir / (name + ".img")
                self.assertEqual(reader.expand(name, out), hashlib.sha256(data).hexdigest())
                self.assertEqual(out.read_bytes(), data, name)
                stream = io.BytesIO()
                reader.expand(name, stream)
                self.assertEqual(stream.getvalue(), data, name)
                self.assertTrue(reader.verify(name))
        full = sum(len(d) for d in self.parts.values())
        self.assertLess(path.stat().st_size, full * 0.75)  # the empty runs cost only a marker

    def test_empty_runs_are_one_marker_each(self):
        writer = j5b.Writer(self.dir / "c.j5b", {})
        sink = writer.begin("p", 1 << 30)
        sink("data", 0, b"x" * B)
        sink("zero", B, (1 << 30) - 2 * B)
        sink("data", (1 << 30) - B, b"y" * B)
        writer.end()
        path = writer.finish()
        self.assertLess(path.stat().st_size, 3 * B)
        self.assertEqual(j5b.Reader(path).read("p", (1 << 30) - B - 2, 4), b"\0\0yy")

    def test_random_reads_across_record_boundaries(self):
        reader = j5b.Reader(self.write("dfu", chunk=B + 17))
        rng = random.Random(3)
        for name, data in self.parts.items():
            points = [0, len(data) - 1, len(data)] + [rng.randrange(len(data)) for _ in range(60)]
            points += [n * B + d for n in (4, 5, 12, 21, 30) for d in (-1, 0, 1) if 0 <= n * B + d < len(data)]
            for offset in points:
                for length in (1, 2, B, 3 * B + 5, 2 << 20):
                    self.assertEqual(reader.read(name, offset, length), data[offset:offset + length], (name, offset, length))
            self.assertEqual(reader.source(name).read(B - 3, 10), data[B - 3:B + 7])

    def test_a_flipped_byte_is_caught_with_a_clear_message(self):
        path = self.write()
        good = path.read_bytes()
        reader = j5b.Reader(path)
        cases = {20: "header doesn't match its checksum",  # inside the metadata
                 len(good) - 60: "index doesn't match its checksum"}
        part = reader.partitions["no-empty"]
        cases[part["start"] + 100] = "no-empty partition doesn't match its SHA-256"
        for at, message in cases.items():
            bad = bytearray(good)
            bad[at] ^= 0x40
            path.write_bytes(bytes(bad))
            with self.assertRaises(j5b.J5bError) as caught:
                j5b.Reader(path).expand("no-empty", self.dir / "out.img")
            self.assertIn(message, str(caught.exception))
            self.assertFalse((self.dir / "out.img").exists())  # a bad expansion leaves no file
        path.write_bytes(good[:-10])
        with self.assertRaisesRegex(j5b.J5bError, "didn't finish saving"):
            j5b.Reader(path)
        bad = bytearray(good)
        bad[reader.partitions["odd"]["start"]] = ord("Q")  # a record kind that doesn't exist
        path.write_bytes(bytes(bad))
        self.assertFalse(j5b.Reader(path).verify("odd"))
        self.assertTrue(j5b.Reader(path).verify("no-empty"))

    def test_a_stopped_partition_is_dropped_and_out_of_order_data_refused(self):
        writer = j5b.Writer(self.dir / "d.j5b", {"planned": ["a", "b"]})
        writer.begin("a", B)("data", 0, b"a" * B)
        writer.end()
        sink = writer.begin("b", 4 * B)
        sink("data", 0, b"b" * B)
        with self.assertRaisesRegex(j5b.J5bError, "out of order"):
            sink("data", 2 * B, b"b")
        with self.assertRaisesRegex(j5b.J5bError, "ended after"):
            writer.end()
        path = writer.finish(status="stopped")
        reader = j5b.Reader(path)
        self.assertEqual(list(reader.partitions), ["a"])
        self.assertEqual(reader.read("a", 0, B), b"a" * B)
        with self.assertRaisesRegex(j5b.J5bError, "no b partition"):
            reader.read("b", 0, 1)

    def test_not_a_j5b_and_a_newer_format(self):
        (self.dir / "x.j5b").write_bytes(b"hello" * 100)
        with self.assertRaisesRegex(j5b.J5bError, "not a Jibo 5x1 Backup"):
            j5b.Reader(self.dir / "x.j5b")
        path = self.write()
        raw = bytearray(path.read_bytes())
        struct.pack_into("<H", raw, 8, 9)
        path.write_bytes(bytes(raw))
        with self.assertRaisesRegex(j5b.J5bError, "newer BEep"):
            j5b.Reader(path)

    def test_pack_file(self):
        source = self.dir / "src.img"
        source.write_bytes(self.parts["zeros-everywhere"])
        writer = j5b.Writer(self.dir / "e.j5b", {})
        digest = j5b.pack_file(writer, "p", source)
        reader = j5b.Reader(writer.finish())
        self.assertEqual(digest, reader.expand("p", self.dir / "back.img"))
        self.assertEqual((self.dir / "back.img").read_bytes(), source.read_bytes())


if __name__ == "__main__":
    unittest.main()
