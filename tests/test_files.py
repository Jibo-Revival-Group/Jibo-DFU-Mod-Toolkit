"""Personal backups (jibo_files + the .j5b file sets) on synthetic ext4 skills partitions and a fake block device.

The fake robot has memories, photos, recordings and factory calibration, plus skills and media files filled
with a marker pattern: the read log must never contain a whole filesystem block of that pattern.
"""
import hashlib
import io
import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import jibo_bench as bench
import jibo_calibration
import jibo_files as files
import jibo_images as images
import jibo_j5b as j5b
from test_bench import FakeDevice, fsck, fill_free

TOOLS = all(shutil.which(tool) for tool in ("mke2fs", "debugfs", "e2fsck"))
MIB = 1024 * 1024
OTHER = b"OTHER-FILE-DATA!"  # every byte of every file that isn't part of a personal backup


def build_robot(work, block_size, size=64 * MIB, extra=()):
    tree = work / "tree"
    personal = {
        "jibo/Knowledge/people/owner.json": b'{"name": "Zane"}',
        "jibo/Knowledge/memories.db": os.urandom(700_000),
        "jibo/Knowledge/empty": b"",
        "jibo/Photos/p1.jpg": os.urandom(1_300_000),
        "jibo/Photos/2026/p2.jpg": os.urandom(90_000),
        "jibo/Recordings/r1.wav": os.urandom(250_000),
        "mfg/calibration_manifest.json": b'{"result": "PASS"}',
    }
    other = {"jibo/Jibo/Skills/@be/be/index.js": 300_000, "jibo/Jibo/Skills/other/keep.js": 5000,
             "jibo/Media/song.mp3": 2_000_000, "ota/package.tar": 400_000}
    for name, data in personal.items():
        (tree / name).parent.mkdir(parents=True, exist_ok=True)
        (tree / name).write_bytes(data)
    for name, length in other.items():
        (tree / name).parent.mkdir(parents=True, exist_ok=True)
        (tree / name).write_bytes((OTHER * (length // len(OTHER) + 1))[:length])
    os.symlink("p1.jpg", tree / "jibo/Photos/latest.jpg")
    os.symlink("x" * 80, tree / "jibo/Photos/long-link")  # too long to live in the inode
    os.chmod(tree / "jibo/Knowledge/memories.db", 0o600)
    os.chmod(tree / "jibo/Photos/2026", 0o750)
    for path in [tree / "jibo/Knowledge", *(tree / "jibo/Knowledge").rglob("*")]:
        os.lchown(path, 2000, 2000)
    for number, path in enumerate(sorted(tree.rglob("*"))):
        os.utime(path, (1_700_000_000 + number, 1_700_000_000 + number), follow_symlinks=False)
    robot = work / "skills.img"
    subprocess.run(["mke2fs", "-q", "-F", "-t", "ext4", "-O", bench.FEATURES, "-b", str(block_size), "-I", "128",
                    "-i", "8192", *extra, "-d", str(tree), str(robot), str(size // block_size)], check=True)
    fill_free(robot)
    return tree, robot, size


def host_entries(tree, roots):
    """What the backup should hold for each root, read from the folder the image was made from."""
    found = []
    for root in roots:
        top = tree / root.lstrip("/")
        if not top.exists():
            continue
        for path in [top] + sorted(top.rglob("*")):
            info = path.lstat()
            entry = {"path": "/" + str(path.relative_to(tree)), "mode": stat.S_IMODE(info.st_mode), "uid": info.st_uid,
                     "gid": info.st_gid, "mtime": int(info.st_mtime)}
            if path.is_symlink():
                entry.update(type="link", target=os.readlink(path))
            elif path.is_dir():
                entry.update(type="dir")
            else:
                entry.update(type="file", sha256=hashlib.sha256(path.read_bytes()).hexdigest(), size=info.st_size)
            found.append(entry)
    return sorted(found, key=lambda e: e["path"])


def comparable(entries):
    keep = ("path", "type", "mode", "uid", "gid", "mtime", "target", "sha256")
    return sorted(({k: e[k] for k in keep if k in e} | ({"size": e["size"]} if e["type"] == "file" else {})
                   for e in entries), key=lambda e: e["path"])


def saved_backup(work, robot, size, device=None):
    """A personal .j5b (a small var and the skills file set) made through the device; returns its Reader."""
    var = work / "var.img"
    work.mkdir(parents=True, exist_ok=True)
    var.write_bytes(b"var".ljust(1 << 20, b"\0"))
    writer = j5b.Writer(work / "personal.j5b", {"kind": "jibo-5x1-backup"})
    j5b.pack_file(writer, "var", var)
    writer.begin_files("skills", files.FOLDERS)
    device = device or FakeDevice(robot)
    counts = files.capture(device.read, size, files.FOLDERS, writer.add_file, log=lambda line: None)
    writer.finish(status="complete")
    return j5b.Reader(work / "personal.j5b"), counts


@unittest.skipUnless(TOOLS, "ext4 tools are required")
class CaptureTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name)

    def test_the_backup_holds_every_personal_file_exactly_and_reads_no_other_file(self):
        meta_bg = ("-O", "meta_bg", "-g", "1024")  # some Jibos' factory layout
        for block_size, extra in ((4096, ()), (1024, ()), (1024, meta_bg)):
            with self.subTest(block_size=block_size, extra=extra):
                work = self.work / (str(block_size) + "-" + str(len(extra)))
                tree, robot, size = build_robot(work, block_size, extra=extra)
                device = FakeDevice(robot)
                reader, counts = saved_backup(work, robot, size, device)
                saved = reader.file_sets["skills"]
                self.assertEqual(saved["roots"], list(files.FOLDERS))
                self.assertEqual(comparable(saved["entries"]), host_entries(tree, files.FOLDERS))
                for entry in saved["entries"]:
                    if entry["type"] == "file":
                        data = b"".join(reader.file_chunks(entry))
                        self.assertEqual(data, (tree / entry["path"].lstrip("/")).read_bytes(), entry["path"])
                self.assertTrue(reader.verify("var") and reader.verify_files("skills"))
                self.assertEqual(counts["files"], 7)
                # Read log: metadata and the wanted files only. No 4 KiB unit read (the mailbox's block) is all
                # another file's data; with 1 KiB filesystem blocks a unit can share a metadata block with one.
                pattern, image = OTHER * (4096 // len(OTHER)), robot.read_bytes()
                for offset, length in device.reads:
                    for unit in range(offset // 4096, -(-(offset + length) // 4096)):
                        self.assertNotEqual(image[unit * 4096:(unit + 1) * 4096], pattern,
                                            "read another file's data at unit {}".format(unit))
                wanted = sum(e["size"] for e in saved["entries"] if e["type"] == "file")
                read = sum(length for _, length in device.reads)
                self.assertLess(read, wanted + 2 * MIB, "only metadata besides the files")

    def test_a_missing_folder_is_skipped(self):
        tree, robot, size = build_robot(self.work, 4096)
        lines = []
        writer = j5b.Writer(self.work / "x.j5b", {})
        writer.begin_files("skills", ["/jibo/Nothing", "/mfg"])
        files.capture(FakeDevice(robot).read, size, ["/jibo/Nothing", "/mfg"], writer.add_file, log=lines.append)
        writer.finish()
        self.assertEqual([e["path"] for e in j5b.Reader(self.work / "x.j5b").file_sets["skills"]["entries"]],
                         ["/mfg", "/mfg/calibration_manifest.json"])
        self.assertIn("Jibo has no /jibo/Nothing; nothing to copy there.", lines)

    def test_every_calibration_item_the_toolkit_knows_is_in_a_personal_backup(self):
        roots = files.personal_roots()
        self.assertEqual(roots["skills"], list(files.FOLDERS))
        self.assertEqual(roots["rootfs"], ["/etc/pointercal"])
        for item in jibo_calibration.ITEMS:
            covered = item.partition == "var" or any(
                item.image_path == root or item.image_path.startswith(root + "/") for root in roots[item.partition])
            self.assertTrue(covered, item.key)


@unittest.skipUnless(TOOLS, "ext4 tools are required")
class RestoreTests(unittest.TestCase):
    extra = ()

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name)
        self.tree, self.robot, self.size = build_robot(self.work, 1024, extra=self.extra)
        self.reader, _ = saved_backup(self.work, self.robot, self.size)
        self.saved = self.reader.file_sets["skills"]

    def other_files(self):
        found = {}
        for name in ("/jibo/Jibo/Skills/@be/be/index.js", "/jibo/Jibo/Skills/other/keep.js", "/jibo/Media/song.mp3",
                     "/ota/package.tar"):
            found[name] = (images._extract(self.robot, name, self.work / "out"),
                           subprocess.run(["debugfs", "-R", "stat " + name, str(self.robot)], capture_output=True,
                                          text=True).stdout.split("Generation")[0])
        return found

    def change_robot(self, script):
        subprocess.run(["debugfs", "-w", "-f", "-", str(self.robot)], input=script, text=True, capture_output=True,
                       check=True)

    def restore(self):
        device = FakeDevice(self.robot)
        result = files.restore(device, self.size, self.saved, self.reader.file_chunks, self.work / "restore",
                               log=lambda line: None)
        self.assertEqual(fsck(self.robot).returncode, 0, fsck(self.robot).stdout)
        again, _ = saved_backup(self.work / "again", self.robot, self.size)
        self.assertEqual(comparable(again.file_sets["skills"]["entries"]), comparable(self.saved["entries"]))
        return device, result

    def test_restore_puts_his_files_back_and_leaves_every_other_file_alone(self):
        (self.work / "new").write_bytes(os.urandom(50_000))
        self.change_robot("rm /jibo/Knowledge/memories.db\nrm /jibo/Photos/2026/p2.jpg\nrmdir /jibo/Photos/2026\n"
                          "write {} /jibo/Knowledge/stranger.json\nrm /mfg/calibration_manifest.json\n".format(
                              self.work / "new"))
        others = self.other_files()
        before = self.robot.read_bytes()
        device, result = self.restore()
        self.assertEqual(result["status"], "verified")
        self.assertEqual(self.other_files(), others)
        self.assertIsNone(images._extract(self.robot, "/jibo/Knowledge/stranger.json", self.work / "out", optional=True))
        after = self.robot.read_bytes()
        differ = {u for u in range(self.size // 4096) if after[u * 4096:(u + 1) * 4096] != before[u * 4096:(u + 1) * 4096]}
        self.assertTrue(differ <= device.written_units())

    def test_restore_after_his_folders_were_wiped(self):
        script = "".join("rm {}\n".format(e["path"]) for e in reversed(self.saved["entries"]) if e["type"] != "dir")
        script += "".join("rmdir {}\n".format(e["path"]) for e in reversed(self.saved["entries"]) if e["type"] == "dir")
        self.change_robot(script)
        self.assertIsNone(images._extract(self.robot, "/mfg/calibration_manifest.json", self.work / "o", optional=True))
        self.restore()

    def test_restoring_onto_an_unchanged_robot_keeps_everything_else(self):
        others = self.other_files()
        self.restore()
        self.assertEqual(self.other_files(), others)

    def test_a_damaged_backup_file_writes_nothing(self):
        entry = next(e for e in self.saved["entries"] if e["path"] == "/jibo/Photos/p1.jpg")
        raw = bytearray(self.reader.path.read_bytes())
        raw[entry["at"] + 10] ^= 1
        self.reader.path.write_bytes(bytes(raw))
        snapshot = self.robot.read_bytes()
        device = FakeDevice(self.robot)
        with self.assertRaisesRegex(j5b.J5bError, "p1.jpg doesn't match its SHA-256"):
            files.restore(device, self.size, self.saved, j5b.Reader(self.reader.path).file_chunks,
                          self.work / "restore", log=lambda line: None)
        self.assertEqual((device.writes, self.robot.read_bytes() == snapshot), ([], True))


class MetaBgRestoreTests(RestoreTests):
    extra = ("-O", "meta_bg", "-g", "1024")


class FormatTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name)

    def test_a_version_1_0_backup_still_opens_and_has_no_file_sets(self):
        image = self.work / "var.img"
        image.write_bytes(os.urandom(8192) + bytes(8192))
        with mock.patch.object(j5b, "VERSION", (1, 0)):
            writer = j5b.Writer(self.work / "old.j5b", {})
            j5b.pack_file(writer, "var", image)
            writer.finish(status="complete")
        reader = j5b.Reader(self.work / "old.j5b")
        out = io.BytesIO()
        reader.expand("var", out)
        self.assertEqual((out.getvalue(), reader.file_sets), (image.read_bytes(), {}))

    def test_a_file_must_arrive_at_its_size(self):
        writer = j5b.Writer(self.work / "x.j5b", {})
        writer.begin_files("skills", ["/mfg"])
        with self.assertRaisesRegex(j5b.J5bError, "changed size"):
            writer.add_file({"path": "/mfg/a", "type": "file", "size": 5}, [b"abc"])
        writer.close()


if __name__ == "__main__":
    unittest.main()
