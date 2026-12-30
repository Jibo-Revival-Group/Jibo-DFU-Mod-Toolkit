"""Mod Jibo's USB install of 5x1 (jibo_bench), on synthetic ext4 images and a fake block device.

The fake device stands in for the loader's block mailbox (jibo_block_rpc): read/write/hashes on a
partition file. Skills tests fill the free blocks of the "robot" with junk first, like a used eMMC.
"""
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import unittest
import unittest.mock
from pathlib import Path

import jibo_bench as bench
import jibo_images as images

TOOLS = all(shutil.which(tool) for tool in ("mke2fs", "debugfs", "e2fsck"))
MIB = 1024 * 1024


class FakeDevice:
    """One partition through the block mailbox's host API, with a log of what was asked."""

    def __init__(self, path):
        self.path, self.reads, self.writes, self.hashed, self.seen = Path(path), [], [], 0, set()

    def _see(self, offset, length):
        self.seen.update(range(offset // bench.BLOCK, -(-(offset + length) // bench.BLOCK)))

    def read(self, offset, length):
        self.reads.append((offset, length))
        self._see(offset, length)
        with self.path.open("rb") as stream:
            stream.seek(offset)
            return stream.read(length)

    def write(self, offset, data):
        assert offset % bench.BLOCK == 0 and len(data) % bench.BLOCK == 0 and data
        unseen = set(range(offset // bench.BLOCK, (offset + len(data)) // bench.BLOCK)) - self.seen
        assert not unseen, "like the mailbox: read or hash block {} before writing it".format(min(unseen or {0}))
        self.writes.append((offset, len(data)))
        with self.path.open("r+b") as stream:
            stream.seek(offset)
            stream.write(data)

    def hashes(self, offset, count):
        self.hashed += count
        self._see(offset, count * bench.BLOCK)
        data = FileReader(self.path).read(offset, count * bench.BLOCK)
        return [hashlib.sha256(data[i * bench.BLOCK:(i + 1) * bench.BLOCK]).hexdigest() for i in range(count)]

    def written_units(self):
        return {offset // bench.BLOCK + i for offset, length in self.writes for i in range(length // bench.BLOCK)}


class FileReader(bench.FileSource):
    pass


def make_package(path, files=(), dirs=(), links=(), uid=0, gid=1000, devices=(), packed="bz2"):
    """A BEaker-format package: an outer tar with ./filesystem.tar.bz2 (bzip2 or xz inside) and a postinstall."""
    inner = io.BytesIO()
    with tarfile.open(fileobj=inner, mode="w:" + packed) as tar:
        root = tarfile.TarInfo("./")
        root.type, root.mode = tarfile.DIRTYPE, 0o755
        tar.addfile(root)
        for name in dirs:
            info = tarfile.TarInfo("./" + name)
            info.type, info.mode, info.uid, info.gid = tarfile.DIRTYPE, 0o750, uid, gid
            tar.addfile(info)
        for name, data, mode in files:
            info = tarfile.TarInfo("./" + name)
            info.size, info.mode, info.uid, info.gid = len(data), mode, uid, gid
            tar.addfile(info, io.BytesIO(data))
        for name, target in links:
            info = tarfile.TarInfo("./" + name)
            info.type, info.linkname, info.uid, info.gid = tarfile.SYMTYPE, target, uid, gid
            tar.addfile(info)
        for name, major, minor in devices:
            info = tarfile.TarInfo("./" + name)
            info.type, info.mode, info.devmajor, info.devminor = tarfile.CHRTYPE, 0o600, major, minor
            tar.addfile(info)
    with tarfile.open(path, "w") as outer:
        for name, data in (("./filesystem.tar.bz2", inner.getvalue()), ("./postinstall", b"#!/bin/sh\nexit 0\n")):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            outer.addfile(info, io.BytesIO(data))
    return Path(path)


def debugfs(image, command):
    return subprocess.run(["debugfs", "-R", command, str(image)], capture_output=True, text=True).stdout


def fsck(image):
    return subprocess.run(["e2fsck", "-fn", str(image)], capture_output=True, text=True)


def fill_free(image):
    """Junk in every 4 KiB block the filesystem doesn't use, like a robot's well-used eMMC."""
    size = image.stat().st_size
    used = bench.Ext4(bench.FileSource(image).read, size).allocated()
    with image.open("r+b") as stream:
        for unit in range(size // bench.BLOCK):
            if unit not in used:
                stream.seek(unit * bench.BLOCK)
                stream.write(bytes([0xA5]) * bench.BLOCK)


@unittest.skipUnless(TOOLS, "ext4 tools are required")
class ServicesImageTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name)
        files = [("bin/jibo-service-version", b"Release-13.1.0-20261204\x00", 0o750),
                 ("etc/jibo-jetstream-service.json", b'{"HubClient":{"override":{"hub_hostname":"api.5x1.com"}}}', 0o640),
                 ("bin/jibo-ssm/index.js", b"// ssm\n" * 3000, 0o640),
                 ("lib/big.bin", os.urandom(3 * MIB), 0o644)]
        self.package = make_package(self.work / "bench-services.tar", files, dirs=("bin", "etc", "lib", "bin/jibo-ssm"),
                                    links=(("bin/ssm", "jibo-ssm/index.js"),))
        self.files = files
        self.size = 48 * MIB

    def build(self, name="services.img"):
        return bench.build_image(self.package, self.work / name, self.work / ("build-" + name), size=self.size)

    def test_build_makes_a_clean_full_size_stock_format_filesystem_with_owners_and_modes(self):
        image = self.build()
        self.assertEqual(image.stat().st_size, self.size)
        self.assertEqual(fsck(image).returncode, 0)
        features = subprocess.run(["dumpe2fs", "-h", str(image)], capture_output=True, text=True).stdout
        self.assertIn("Block size:               1024", features)
        self.assertIn("Filesystem features:      has_journal dir_index extent uninit_bg\n", features)
        self.assertIn("Default mount options:    (none)", features)  # like the stock images
        for name, data, mode in self.files:
            self.assertEqual(images._extract(image, "/" + name, self.work / "out"), data)
            stat = debugfs(image, "stat /" + name)
            self.assertIn("Mode:  0{:o}".format(mode), stat)
            self.assertRegex(stat, r"User:\s+0\s+Group:\s+1000")
        self.assertIn("Fast link dest: \"jibo-ssm/index.js\"", debugfs(image, "stat /bin/ssm"))

    def test_a_package_opens_the_same_whether_its_files_are_bzip2_or_xz(self):
        found = []
        for packed, magic in (("bz2", b"BZh"), ("xz", b"\xfd7zXZ")):
            package = make_package(self.work / (packed + ".tar"), [("bin/a", b"one" * 9000, 0o755), ("etc/b", b"two", 0o644)],
                                   dirs=("bin", "etc"), links=(("bin/c", "a"),), packed=packed)
            with tarfile.open(package) as outer:
                self.assertTrue(outer.extractfile("./filesystem.tar.bz2").read(5).startswith(magic))
            found.append([entry[:5] + ((entry[5].read_bytes() if entry[0] == "file" else entry[5]),)
                          for entry in bench.package_entries(package, self.work / ("open-" + packed))])
        self.assertEqual(found[0], found[1])
        self.assertEqual(len(found[0]), 5)

    def test_building_the_same_package_twice_gives_the_same_blocks(self):
        self.assertEqual(images.sha256_file(self.build("a.img")), images.sha256_file(self.build("b.img")))

    def test_install_writes_only_differing_used_blocks_and_leaves_unused_ones(self):
        image = self.build()
        robot = self.work / "robot-services.img"
        with robot.open("wb") as stream:
            stream.write(os.urandom(self.size))  # an old, different filesystem
        before = robot.read_bytes()
        device = FakeDevice(robot)
        result = bench.install_image(device, image, log=lambda line: None)
        self.assertEqual(result["status"], "verified")
        self.assertEqual(fsck(robot).returncode, 0)
        self.assertEqual(images._extract(robot, "/lib/big.bin", self.work / "out"), self.files[3][1])
        used = bench.Ext4(bench.FileSource(image).read, self.size).allocated()
        written = device.written_units()
        self.assertTrue(written <= used)
        self.assertLess(len(written) * bench.BLOCK, self.size // 2)
        after = robot.read_bytes()
        unused = [u for u in range(self.size // bench.BLOCK) if u not in used][:500]
        self.assertTrue(all(after[u * 4096:(u + 1) * 4096] == before[u * 4096:(u + 1) * 4096] for u in unused))
        self.assertEqual(device.reads, [])  # only hashes cross USB

        again = FakeDevice(robot)
        self.assertEqual(bench.install_image(again, image, log=lambda line: None), {"status": "unchanged", "blocks": 0})
        self.assertEqual(again.writes, [])

    def test_a_device_with_a_bigger_gap_is_asked_once_and_every_check_says_progress(self):
        robot = self.work / "robot.img"
        robot.write_bytes(bytes(1 << 20))
        device, lines, calls = FakeDevice(robot), [], []
        hashes = device.hashes
        device.hashes = lambda offset, count: calls.append(count) or hashes(offset, count)
        self.assertEqual(bench._differing(device, [0, 200], lambda u: bytes(bench.BLOCK), lines.append), [])
        self.assertEqual((calls, lines), ([1, 1], ["Checked 0.0/0.0 MiB"]))  # mailbox: split at gaps > 64
        device.gap, calls[:] = 256, []
        bench._differing(device, [0, 200], lambda u: bytes(bench.BLOCK))
        self.assertEqual(calls, [201])

    def test_slow_mode_device_without_hashes_works_through_reads(self):
        image = self.build()
        robot = self.work / "robot.img"
        robot.write_bytes(bytes(self.size))

        class ReadWrite:
            read, write, _see = FakeDevice.read, FakeDevice.write, FakeDevice._see

            def __init__(self, path):
                self.path, self.reads, self.writes, self.seen = path, [], [], set()
        result = bench.install_image(bench.ReadHashes(ReadWrite(robot)), image, log=lambda line: None)
        self.assertEqual(result["status"], "verified")
        self.assertEqual(fsck(robot).returncode, 0)

    def test_a_block_that_reads_back_wrong_is_an_error(self):
        image = self.build()
        robot = self.work / "robot.img"
        robot.write_bytes(bytes(self.size))
        device = FakeDevice(robot)
        device.write = lambda offset, data: None  # the loader drops the write
        with self.assertRaises(bench.BenchError):
            bench.install_image(device, image, log=lambda line: None)


@unittest.skipUnless(TOOLS, "ext4 tools are required")
class SkillsEditTests(unittest.TestCase):
    """BEam onto a small fake skills partition that has memories, photos and another skill."""
    extra = ()  # more mke2fs options

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name)
        tree = self.work / "tree"
        skills = tree / "jibo/Jibo/Skills"
        for index in range(300):  # an old @be/be with nested node_modules
            path = skills / "@be/be/node_modules/m{}/lib/f{}.js".format(index % 40, index)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(os.urandom(700 + index * 13))
        (skills / "@be/be/index.html").write_text("old be")
        (skills / "@be/be/big.bin").write_bytes(os.urandom(2 * MIB))
        (skills / "jibo-tbd").mkdir()
        (skills / "jibo-tbd/package.json").write_text('{"version":"stock"}')
        (skills / "other-skill").mkdir()
        (skills / "other-skill/keep.js").write_bytes(os.urandom(5000))
        os.symlink("keep.js", skills / "other-skill/link.js")
        (skills / "phoenix-be-11-0-1-parity/lib").mkdir(parents=True)  # a Phoenix skill folder
        (skills / "phoenix-be-11-0-1-parity/lib/region_config.json").write_text('{"endpoint":"http://phoenix"}')
        self.keep = {"/jibo/Knowledge/memory.json": os.urandom(20000), "/jibo/Photos/p1.jpg": os.urandom(300000),
                     "/mfg/calibration.json": os.urandom(3000)}
        for name, data in self.keep.items():
            path = tree / name.lstrip("/")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        self.size = 96 * MIB
        self.robot = self.work / "skills.img"
        subprocess.run(["mke2fs", "-q", "-F", "-t", "ext4", "-O", bench.FEATURES, "-b", "1024", "-I", "128",
                        "-i", "4096", *self.extra, "-d", str(tree), str(self.robot), str(self.size // 1024)], check=True)
        fill_free(self.robot)
        self.be = [("index.html", b"5x1 be", 0o644), ("node_modules/jibo/lib/jibo.js", os.urandom(40000), 0o640)] + [
            ("node_modules/n{}/f.js".format(i), os.urandom(3000), 0o644) for i in range(200)]
        self.packages = {
            "@be/be": make_package(self.work / "beam-be.tar", self.be, links=(("start.js", "index.html"),)),
            "jibo-tbd": make_package(self.work / "beam-jibo-tbd.tar", [("package.json", b'{"version":"5x1"}', 0o644)]),
            "oobe-config": make_package(self.work / "beam-oobe-config.tar", [("config.json", b"{}", 0o644)]),
        }

    def check_robot(self):
        self.assertEqual(fsck(self.robot).returncode, 0, fsck(self.robot).stdout)
        for name, data in self.keep.items():
            self.assertEqual(images._extract(self.robot, name, self.work / "out"), data, name)
        base = "/jibo/Jibo/Skills/"
        # only BEam's folders are left in Skills: stock, Phoenix's and any other skills are gone
        listing = debugfs(self.robot, "ls -p " + base) + debugfs(self.robot, "ls -p " + base + "@be")
        names = {line.split("/")[5] for line in listing.splitlines() if line.count("/") >= 6} - {".", ".."}
        self.assertEqual(names, {"@be", "be", "jibo-tbd", "oobe-config"})
        for name, data, _ in self.be:
            self.assertEqual(images._extract(self.robot, base + "@be/be/" + name, self.work / "out"), data)
        self.assertIn("Mode:  0777", debugfs(self.robot, "stat " + base + "@be/be/index.html"))
        self.assertEqual(images._extract(self.robot, base + "jibo-tbd/package.json", self.work / "out"), b'{"version":"5x1"}')
        self.assertEqual(images._extract(self.robot, base + "oobe-config/config.json", self.work / "out"), b"{}")
        self.assertIsNone(images._extract(self.robot, base + "@be/be/big.bin", self.work / "out", optional=True))
        self.assertIsNone(images._extract(self.robot, base + "@be/be/node_modules/m1/lib/f1.js",
                                          self.work / "out", optional=True))

    def test_beam_replaces_every_skill_folder_and_keeps_his_files(self):
        before = self.robot.read_bytes()
        device = FakeDevice(self.robot)
        result = bench.replace_folders(device, self.size, self.packages, self.work / "edit", log=lambda line: None)
        self.assertEqual(result["status"], "verified")
        self.check_robot()
        read = sum(length for _, length in device.reads)
        self.assertLess(read, self.size // (2 if self.extra else 4))  # only metadata and what the edit touches
        after = self.robot.read_bytes()
        differ = {u for u in range(self.size // 4096) if after[u * 4096:(u + 1) * 4096] != before[u * 4096:(u + 1) * 4096]}
        self.assertTrue(differ <= device.written_units())
        self.assertEqual(len(device.written_units()), result["blocks"])
        self.assertTrue((self.work / "edit/rollback-blocks.bin").is_file())

    def test_a_stray_byte_after_a_name_length_is_ignored_like_jibos_kernel_does(self):
        """Without the filetype feature, a folder the kernel makes in a reused block keeps an old byte there in "..".
        It must not become part of the name's length."""
        fs = bench.Ext4(bench.FileSource(self.robot).read, self.size)
        folders, seen = [2], []
        for number in folders:  # grows while it runs
            seen.append(fs.blocks(fs.inode(number))[0] * fs.bs + 12 + 7)
            folders += [ino for _, ino in fs.entries(fs.inode(number)) if fs.inode(ino)[1] >> 4 == 4]
        with self.robot.open("r+b") as stream:
            for at in seen:
                stream.seek(at)
                stream.write(b"o")
        self.assertIn("'..' in /jibo/Jibo/Skills/@be/be ", fsck(self.robot).stdout)
        fs = bench.Ext4(bench.FileSource(self.robot).read, self.size)
        self.assertIn('rmdir "/jibo/Jibo/Skills/other-skill"', fs.removal(bench.SKILLS_ROOT + "/other-skill"))
        device = FakeDevice(self.robot)
        with self.assertRaises(bench.Damaged):  # e2fsck counts the byte as an error, so BEep tidies it first
            bench.replace_folders(device, self.size, self.packages, self.work / "edit", log=lambda line: None)
        self.assertEqual(device.writes, [])
        subprocess.run(["e2fsck", "-fp", str(self.robot)], capture_output=True)
        bench.replace_folders(device, self.size, self.packages, self.work / "edit", log=lambda line: None)
        self.check_robot()

    def test_prefetch_reads_each_run_once_and_mirrors_it(self):
        device = FakeDevice(self.robot)
        fs = bench.Ext4(device.read, self.size, self.work / "sparse.img")
        device.reads.clear()
        wanted = list(range(5000, 5600)) + [7000, 7001, 9000]
        fs.prefetch(wanted, most=256)
        self.assertEqual(len(device.reads), 5)  # 600 units in 256-unit requests, then two more runs
        image, robot = (self.work / "sparse.img").read_bytes(), self.robot.read_bytes()
        for unit in wanted:
            self.assertEqual(fs.units[unit], robot[unit * bench.BLOCK:(unit + 1) * bench.BLOCK])
            self.assertEqual(image[unit * bench.BLOCK:(unit + 1) * bench.BLOCK], fs.units[unit])

    def test_from_the_backup_jibo_is_only_asked_for_hashes(self):
        backup = self.work / "backup-skills.img"
        shutil.copyfile(self.robot, backup)
        device = FakeDevice(self.robot)
        bench.replace_folders(device, self.size, self.packages, self.work / "edit", reference=backup,
                              log=lambda line: None)
        self.assertEqual(device.reads, [])
        self.check_robot()

    def test_a_backup_that_no_longer_matches_jibo_writes_nothing(self):
        backup = self.work / "backup-skills.img"
        shutil.copyfile(self.robot, backup)
        with self.robot.open("r+b") as stream:  # Jibo's superblock block changed after the backup
            stream.seek(2048)
            stream.write(b"\x01")
        snapshot = self.robot.read_bytes()
        device = FakeDevice(self.robot)
        with self.assertRaisesRegex(bench.BenchError, "nothing was written"):
            bench.replace_folders(device, self.size, self.packages, self.work / "edit", reference=backup,
                                  log=lambda line: None)
        self.assertEqual(device.writes, [])
        self.assertEqual(self.robot.read_bytes(), snapshot)

    def test_an_uncleanly_shut_down_partition_is_refused_before_anything_is_written(self):
        with self.robot.open("r+b") as stream:
            stream.seek(1024 + 0x60)
            incompat = int.from_bytes(stream.read(4), "little")
            stream.seek(1024 + 0x60)
            stream.write((incompat | 0x4).to_bytes(4, "little"))  # needs journal recovery
        device = FakeDevice(self.robot)
        with self.assertRaisesRegex(bench.BenchError, "shut down cleanly"):
            bench.replace_folders(device, self.size, self.packages, self.work / "edit", log=lambda line: None)
        self.assertEqual(device.writes, [])


class StoppingDevice(FakeDevice):
    """Every write after the first left ones fails, like a USB error."""
    left = None

    def write(self, offset, data):
        if self.left is not None:
            if self.left <= 0:
                raise OSError("USB error (simulated)")
            self.left -= 1
        super().write(offset, data)


class StoppedEditTests(SkillsEditTests):
    """An edit that stops at any write: seen on Jibo from any computer, undone on the same one."""
    # only this class's own tests: the parent's already ran
    for _name in [n for n in dir(SkillsEditTests) if n.startswith("test_")]:
        locals()[_name] = None
    del _name

    def edit(self, left=None):
        device, work = StoppingDevice(self.robot), Path(tempfile.mkdtemp(dir=self.work))
        device.left = left
        try:
            bench.replace_folders(device, self.size, self.packages, work, log=lambda line: None)
        except OSError:
            pass
        return device, work

    def test_a_stop_at_any_write_is_marked_on_jibo_and_undone_from_the_originals(self):
        clean = self.robot.read_bytes()
        used = bench.Ext4(bench.FileSource(self.robot).read, self.size).allocated()
        same = lambda: all(clean[u * 4096:(u + 1) * 4096] == now[u * 4096:(u + 1) * 4096] for u in used)  # noqa: E731
        total = len(self.edit()[0].writes)
        self.check_robot()
        for cut in range(total):
            with self.subTest(cut=cut):
                self.robot.write_bytes(clean)
                _, work = self.edit(cut)
                now = self.robot.read_bytes()
                if not same():
                    with self.assertRaises(bench.Damaged):
                        bench.Ext4(bench.FileSource(self.robot).read, self.size).editable()
                if (work / "rollback-blocks.json").exists():
                    self.assertTrue(bench.undo(FakeDevice(self.robot), work, log=lambda line: None))
                now = self.robot.read_bytes()
                self.assertTrue(same())
                self.assertEqual(fsck(self.robot).returncode, 0)

    def test_originals_that_dont_fit_change_nothing(self):
        device, work = self.edit(len(self.edit()[0].writes))
        self.assertFalse((work / "rollback-blocks.json").exists())  # finished: nothing to undo
        self.assertFalse(bench.undo(device, work))
        self.setUp()
        _, work = self.edit(12)
        record = json.loads((work / "rollback-blocks.json").read_text())
        saved = (work / "rollback-blocks.bin").read_bytes()
        changed = self.robot.read_bytes()
        for damage in ("another block on Jibo", "the originals", "the record"):
            with self.subTest(damage):
                device = FakeDevice(self.robot)
                if damage == "another block on Jibo":
                    unit = record["blocks"][-1]
                    self.robot.write_bytes(changed[:unit * 4096] + b"new" + changed[unit * 4096 + 3:])
                else:
                    self.robot.write_bytes(changed)
                (work / "rollback-blocks.bin").write_bytes(saved[:-1] + b"?" if damage == "the originals" else saved)
                (work / "rollback-blocks.json").write_text("{" if damage == "the record" else json.dumps(record))
                self.assertFalse(bench.undo(device, work))
                self.assertEqual(device.writes, [])

    def test_damage_behind_a_clean_superblock_is_refused_before_anything_is_written(self):
        """Up to BEep 2.3.3: free counts that don't match the bitmaps, which Jibo's kernel turns into a read-only /opt."""
        subprocess.run(["debugfs", "-w", "-R", "set_bg 3 free_blocks_count 60000", str(self.robot)], check=True, capture_output=True)
        subprocess.run(["debugfs", "-w", "-R", "set_bg 3 checksum calc", str(self.robot)], check=True, capture_output=True)
        bench.Ext4(bench.FileSource(self.robot).read, self.size).editable()  # looks fine
        device = FakeDevice(self.robot)
        with self.assertRaisesRegex(bench.Damaged, "Free blocks count wrong for group #3"):
            bench.replace_folders(device, self.size, self.packages, self.work / "edit", log=lambda line: None)
        self.assertEqual(device.writes, [])

    def test_a_pointer_outside_the_partition_is_damage_not_a_crash(self):
        fs = bench.Ext4(bench.FileSource(self.robot).read, self.size)
        number = fs.lookup("/jibo/Photos/p1.jpg")
        at = fs.group((number - 1) // fs.inodes_per_group)[2] * fs.bs + (number - 1) % fs.inodes_per_group * fs.inode_size
        for mode, field in ((b"\x80\x41", 0x28 + 12 + 8), (b"\x80\x81", 0x68)):  # a folder's extent; an attribute block
            with self.subTest(field=field), self.robot.open("r+b") as stream:
                stream.seek(at)
                stream.write(mode)
                stream.seek(at + field)
                stream.write(b"\xf0\xff\xff\xff")
                stream.flush()
                with self.assertRaises(bench.Damaged):
                    bench.Ext4(FakeDevice(self.robot).read, self.size, self.work / "sparse.img").healthy()

    def test_an_edited_copy_e2fsck_finds_wrong_is_never_written(self):
        device, debugfs = FakeDevice(self.robot), bench._debugfs

        def broken(image, lines, work):
            debugfs(image, lines + ["set_bg 3 free_blocks_count 60000"], work)
        with unittest.mock.patch.object(bench, "_debugfs", broken), self.assertRaises(images.ImageError):
            bench.replace_folders(device, self.size, self.packages, self.work / "edit", log=lambda line: None)
        self.assertEqual(device.writes, [])

    def test_the_sparse_copy_holds_all_that_e2fsck_reads(self):
        fs = bench.Ext4(bench.FileSource(self.robot).read, self.size, self.work / "sparse.img")
        fs.healthy()
        self.assertLess(len(fs.units) * bench.BLOCK, self.size // 3)


META_BG = ("-O", "meta_bg", "-g", "1024")  # 1 MiB groups: several runs of descriptors in a small image


class MetaBgStoppedEditTests(StoppedEditTests):
    extra = META_BG

    test_the_sparse_copy_holds_all_that_e2fsck_reads = None  # tiny groups: nearly all of the image is metadata


class MetaBgSkillsEditTests(SkillsEditTests):
    """The same edits on a META_BG partition (some Jibos' factory layout)."""
    extra = META_BG

    def test_the_image_really_spreads_its_descriptors(self):
        fs = bench.Ext4(bench.FileSource(self.robot).read, self.size)
        self.assertTrue(fs.incompat & 0x10)
        self.assertGreater(fs.groups, 2 * fs.per_desc_block)


@unittest.skipUnless(TOOLS and shutil.which("dumpe2fs"), "ext4 tools are required")
class DescriptorTests(unittest.TestCase):
    def test_groups_and_used_blocks_match_dumpe2fs_in_every_layout(self):
        for block in ("1024", "4096"):
            for options in ("none", "none,meta_bg", "none,sparse_super,meta_bg", "none,extent,uninit_bg,meta_bg",
                            "none,sparse_super,resize_inode", "none,extent,64bit,sparse_super,meta_bg"):
                with self.subTest(block=block, options=options), tempfile.TemporaryDirectory() as work:
                    image, count = Path(work) / "fs.img", 160 * 1024
                    subprocess.run(["mke2fs", "-q", "-F", "-t", "ext4", "-O", options, "-b", block, "-g", "1024", "-N", "9000",
                                    str(image), str(count)], check=True, capture_output=True)
                    fs = bench.Ext4(bench.FileSource(image).read, image.stat().st_size)
                    text = subprocess.run(["dumpe2fs", str(image)], capture_output=True, text=True, check=True).stdout
                    found = [tuple(int(re.search(name + r" at (\d+)", part).group(1))
                                   for name in ("Block bitmap", "Inode bitmap", "Inode table"))
                             for part in re.split(r"\nGroup \d+: ", text)[1:]]
                    self.assertGreater(len(found), 2 * fs.per_desc_block if block == "1024" else 100)
                    self.assertEqual([fs.group(g)[:3] for g in range(fs.groups)], found)
                    used, free = set(), re.findall(r"  Free blocks: (.*)", text)
                    for spans in free:
                        for span in filter(None, spans.split(", ")):
                            low, _, high = span.partition("-")
                            used.update(range(int(low), int(high or low) + 1))
                    want = {b * fs.bs // bench.BLOCK for b in range(fs.first_data, fs.blocks_count) if b not in used} | {0}
                    self.assertEqual(fs.allocated(), want)


@unittest.skipUnless(TOOLS, "ext4 tools are required")
class SystemTests(unittest.TestCase):
    """BEnch's system (the os package) into Jibo's two root slots."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name)
        self.size = 64 * MIB

    def slot(self, name, mounts, release=b"Release-3.3.4-20171010"):
        tree = self.work / ("tree-" + name)
        (tree / "usr/bin").mkdir(parents=True)
        (tree / "usr/bin/jibo-version").write_bytes(os.urandom(3000) + release + b"\x00")
        image = self.work / (name + ".img")
        subprocess.run(["mke2fs", "-q", "-F", "-t", "ext4", "-O", bench.FEATURES, "-b", "1024", "-d", str(tree),
                        str(image), str(self.size // 1024)], check=True)
        subprocess.run(["debugfs", "-w", "-R", "ssv mnt_count {}".format(mounts), str(image)], check=True, capture_output=True)
        fill_free(image)
        return image

    def test_the_slot_jibo_booted_last_is_written_last(self):
        a, b = self.slot("rootfsA", 7), self.slot("rootfsB", 3)
        self.assertEqual(bench.write_order({"rootfsA": FileReader(a), "rootfsB": FileReader(b)}), ["rootfsB", "rootfsA"])
        self.assertEqual(bench.write_order({"rootfsA": FileReader(b), "rootfsB": FileReader(a)}), ["rootfsA", "rootfsB"])
        # equal (both slots the same after an update), unknown, or a slot that isn't ext4: U-Boot's default, rootfsA
        self.assertEqual(bench.write_order({"rootfsA": FileReader(a), "rootfsB": FileReader(a)}), ["rootfsB", "rootfsA"])
        self.assertEqual(bench.write_order({}), ["rootfsB", "rootfsA"])
        junk = self.work / "junk.img"
        junk.write_bytes(os.urandom(4096))
        self.assertEqual(bench.write_order({"rootfsA": FileReader(junk), "rootfsB": FileReader(b)}), ["rootfsA", "rootfsB"])

        class Broken:
            def read(self, offset, length):
                raise OSError("USB")
        self.assertEqual(bench.write_order({"rootfsA": Broken(), "rootfsB": FileReader(b)}), ["rootfsA", "rootfsB"])

    def test_the_system_image_is_a_stock_format_rootfs_and_only_changed_blocks_go_to_jibo(self):
        files = [("usr/bin/jibo-version", b"Release-13.1.0-20261204\x00", 0o755), ("sbin/init", os.urandom(200000), 0o755),
                 ("boot/jibo.fit", os.urandom(2 * MIB), 0o644), ("usr/bin/sudo", b"suid", 0o4755)]
        package = make_package(self.work / "bench-os.tar", files, dirs=("usr", "usr/bin", "sbin", "boot", "dev"), gid=0,
                               devices=(("dev/console", 5, 1),))
        image = bench.build_image(package, self.work / "rootfs.img", self.work / "build", size=self.size, label="rootfs",
                                  inode_ratio=16384)
        info = subprocess.run(["dumpe2fs", "-h", str(image)], capture_output=True, text=True).stdout
        self.assertIn("Filesystem volume name:   rootfs", info)
        self.assertIn("Inode count:              {}".format(self.size // 16384), info)
        self.assertIn("Filesystem features:      has_journal dir_index extent uninit_bg\n", info)
        self.assertEqual(image.stat().st_size, self.size)
        self.assertIn("Mode:  04755", debugfs(image, "stat /usr/bin/sudo"))
        self.assertEqual(fsck(image).returncode, 0)
        self.assertRegex(debugfs(image, "stat /dev/console"), r"Type: character special\s+Mode:  0600[\s\S]*major/minor number: 05:01")
        robot = self.slot("rootfsB", 1)
        device = FakeDevice(robot)
        self.assertEqual(bench.install_image(device, image, log=lambda line: None, label="system")["status"], "verified")
        self.assertEqual(fsck(robot).returncode, 0)
        for name, data, _ in files:
            self.assertEqual(images._extract(robot, "/" + name, self.work / "out"), data)
        used = bench.Ext4(bench.FileSource(image).read, self.size).allocated()
        self.assertTrue(device.written_units() <= used)
        self.assertEqual(device.reads, [])
        # every block the new filesystem uses (its metadata included) is the image's: nothing of the old system
        # can show through; only blocks it marks free keep old bytes, and nothing reads those
        new, old = image.read_bytes(), robot.read_bytes()
        self.assertEqual([u for u in sorted(used) if new[u * 4096:(u + 1) * 4096] != old[u * 4096:(u + 1) * 4096]], [])
        self.assertNotIn("Release-3.3.4", debugfs(robot, "cat /usr/bin/jibo-version"))


@unittest.skipUnless(TOOLS, "ext4 tools are required")
class VarEditTests(unittest.TestCase):
    STOCK = (b"auto lo\niface lo inet loopback\n\nauto wlan0\niface wlan0 inet dhcp\n"
             b"\tpost-up wireless-startup\n\tpre-down wpa_cli -i wlan0 terminate\n")

    def make_var(self, mode, credentials=None, queue=True, hosts=None):
        var = self.work / (mode + ".ext4")
        with var.open("wb") as stream:
            stream.truncate(16 * MIB)
        subprocess.run(["mke2fs", "-F", "-q", "-t", "ext4", "-b", "1024", str(var)], check=True, capture_output=True)
        for path in ("/jibo", "/etc", "/etc/network"):
            images._run_debugfs(var, "mkdir " + path, writable=True)
        files = [(images.VAR_MODE_PATH, json.dumps({"mode": mode}).encode()), (images.VAR_INTERFACES_PATH, self.STOCK),
                 ("/jibo/identity.json", b'{"serial_number":"keep"}')]
        files += [(bench.CREDENTIALS, credentials)] if credentials is not None else []
        files += [(bench.OTA_QUEUE, b'{"idx":0}')] if queue else []
        files += [(bench.HOSTS, hosts)] if hosts is not None else []
        for path, content in files:
            local = self.work / "input"
            local.write_bytes(content)
            images._run_debugfs(var, "write " + str(local) + " " + path, writable=True)
        return var

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name)

    def get(self, image, path):
        return images._extract(image, path, self.work / "readback", optional=True)

    def test_a_set_up_robot_goes_to_oobe_keeps_his_keys_and_points_at_beaker(self):
        var = self.make_var("int-developer", b'{"accessKeyId":"AK","secretAccessKey":"SK","region":"us","endpoint":"https://api.jibo.com","x":1}')
        before = images.sha256_file(var)
        result = bench.edit_var(var, self.work / "edited.ext4", "Home", "password123")
        edited = self.work / "edited.ext4"
        self.assertEqual((result["previous_mode"], result["mode"], result["oobe"], result["new_keys"]),
                         ("int-developer", "oobe", True, False))
        self.assertEqual(json.loads(self.get(edited, bench.CREDENTIALS)),
                         {"accessKeyId": "AK", "secretAccessKey": "SK", "region": "api",
                          "endpoint": "http://joap.5x1.com:80", "x": 1})
        self.assertEqual(json.loads(self.get(edited, images.VAR_MODE_PATH))["mode"], "oobe")
        self.assertIn(b"ssid=" + b"Home".hex().encode(), self.get(edited, images.VAR_WIFI_PATH))
        self.assertIsNone(self.get(edited, bench.OTA_QUEUE))
        self.assertEqual(self.get(edited, "/jibo/identity.json"), b'{"serial_number":"keep"}')
        self.assertEqual(images.sha256_file(var), before)
        self.assertEqual(fsck(edited).returncode, 0)
        self.assertEqual(sorted(p.name for p in self.work.iterdir()), ["edited.ext4", "input", "int-developer.ext4", "readback"])

    def test_an_oobe_robot_stays_in_oobe_and_gets_local_keys_like_pm(self):
        var = self.make_var("oobe", queue=False)
        result = bench.edit_var(var, self.work / "edited.ext4", "Home", open_network=True)
        edited = self.work / "edited.ext4"
        self.assertEqual((result["mode"], result["oobe"], result["new_keys"]), ("oobe", True, True))
        self.assertEqual(json.loads(self.get(edited, images.VAR_MODE_PATH))["mode"], "oobe")
        creds = json.loads(self.get(edited, bench.CREDENTIALS))
        self.assertTrue(creds["accessKeyId"].startswith("local-"))
        self.assertEqual(len(creds["secretAccessKey"]), 64)
        self.assertIn("Mode:  0600", debugfs(edited, "stat " + bench.CREDENTIALS))

    def test_every_mode_ends_in_oobe_with_the_wifi_in_the_same_edit(self):
        for mode in ("normal", "developer", "int-developer", "identified"):
            with self.subTest(mode=mode):
                var = self.make_var(mode, b"{}")
                edited = self.work / (mode + "-edited.ext4")
                result = bench.edit_var(var, edited, "Home", open_network=True)
                self.assertEqual((result["previous_mode"], result["mode"], result["oobe"], result["new_keys"]),
                                 (mode, "oobe", True, True))
                self.assertEqual(json.loads(self.get(edited, images.VAR_MODE_PATH))["mode"], "oobe")
                self.assertIn(b"ssid=" + b"Home".hex().encode(), self.get(edited, images.VAR_WIFI_PATH))

    def test_no_network_leaves_saved_networks_alone_but_still_fixes_stock_wifi_startup(self):
        var = self.make_var("normal", b"{}")
        edited = self.work / "edited.ext4"
        result = bench.edit_var(var, edited, "")
        self.assertEqual((result["mode"], result["wifi_startup_fixed"]), ("oobe", True))
        self.assertEqual(json.loads(self.get(edited, images.VAR_MODE_PATH))["mode"], "oobe")
        self.assertIsNone(self.get(edited, images.VAR_WIFI_PATH))
        self.assertNotEqual(self.get(edited, images.VAR_INTERFACES_PATH), self.STOCK)
        self.assertEqual(fsck(edited).returncode, 0)


    def test_phoenix_server_names_are_taken_out_of_hosts(self):
        hosts = (b"127.0.0.1 localhost\n# superseded by phoenix-repoint: 10.0.0.9 api.jibo.com\n"
                 b"# >>> phoenix-repoint >>>\n# written by repoint-robot.sh -> Phoenix 192.168.1.50\n"
                 b"192.168.1.50 api.jibo.com\n192.168.1.50 api-socket.jibo.com\n# <<< phoenix-repoint <<<\n"
                 b"192.168.1.7 nas\n")
        var = self.make_var("normal", b"{}", hosts=hosts)
        images._run_debugfs(var, "sif " + bench.HOSTS + " mode 0100644", writable=True)
        result = bench.edit_var(var, self.work / "edited.ext4", "Home", open_network=True)
        edited = self.work / "edited.ext4"
        self.assertTrue(result["phoenix_hosts_removed"])
        self.assertEqual(self.get(edited, bench.HOSTS), b"127.0.0.1 localhost\n10.0.0.9 api.jibo.com\n192.168.1.7 nas\n")
        self.assertIn("Mode:  0644", debugfs(edited, "stat " + bench.HOSTS))
        self.assertEqual(fsck(edited).returncode, 0)
        for plain in (None, b"127.0.0.1 localhost\n"):  # no hosts file, or no Phoenix block: left alone
            with self.subTest(hosts=plain):
                var = self.make_var("oobe", b"{}", hosts=plain)
                edited = self.work / "plain-{}.ext4".format(plain is None)
                result = bench.edit_var(var, edited, "Home", open_network=True)
                self.assertFalse(result["phoenix_hosts_removed"])
                self.assertEqual(self.get(edited, bench.HOSTS), plain)


class CredentialsTests(unittest.TestCase):
    def test_pm_step_six(self):
        content, new = bench.credentials(b'{"accessKeyId":"A","secretAccessKey":"S"}')
        self.assertEqual((json.loads(content), new), ({"accessKeyId": "A", "secretAccessKey": "S", "region": "api",
                                                       "endpoint": "http://joap.5x1.com:80"}, False))
        for raw in (None, b"", b"  \n", b"not json", b"[]", b'{"accessKeyId":"A"}'):
            with self.subTest(raw=raw):
                content, new = bench.credentials(raw)
                self.assertTrue(new)
                self.assertEqual(json.loads(content)["endpoint"], "http://joap.5x1.com:80")


if __name__ == "__main__":
    unittest.main()
