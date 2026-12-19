"""Selected-partition backup and restore checks without USB hardware."""
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import jibo_dfu as j
from test_shofel_transport import make_gpt_prefix


TAG = "serial-sha256:" + "a" * 64
PARTS = (("rootfsA", 4096), ("rootfsB", 4096), ("recovery", 1024), ("services", 8192),
         ("var", 2048), ("skills", 2048))


def make_disk(root, parts=PARTS, cut=0):
    """A whole-disk image: GPT in LBA 0-33, then each partition filled with its own letter."""
    disk = bytearray(make_gpt_prefix(names_and_sizes=parts)[:34 * 512])
    layout, lba = {}, 34
    for name, size in parts:
        layout[name] = {"first_lba": lba, "last_lba": lba + size // 512 - 1, "size_bytes": size,
                        "transfer": "partition"}
        disk += name[0].encode() * size
        lba += size // 512
    path = Path(root) / "jibo-full.bin"
    path.write_bytes(bytes(disk[:len(disk) - cut]))
    return path, layout


class PartitionSetTests(unittest.TestCase):
    def test_one_var_backup_remains_valid_after_live_filesystem_uuid_changes(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            image = root / "var.img"
            with image.open("wb") as stream:
                stream.truncate(j.EXPECTED_VAR_SIZE)
                stream.seek(1024 + 56)
                stream.write(b"\x53\xef")
            manifest = root / "backup-manifest.json"
            manifest.write_text(json.dumps({"kind": "jibo-var-backup",
                                            "device_tag": TAG, "sha256": "saved"}))
            backup = {"image": str(image), "manifest": str(manifest),
                      "sha256": "saved"}
            with patch.object(j, "_sha256_file", return_value="saved"):
                j._verify_var_backup_for_robot(
                    backup, TAG, {"ext4_uuid": "different-live-uuid"})

    def test_available_partitions_excludes_unbounded_or_unexposed_gpt_entries(self):
        layout = {
            "var": {"first_lba": 10, "last_lba": 13, "size_bytes": j.EXPECTED_VAR_SIZE},
            "rootfsA": {"first_lba": 20, "last_lba": 23, "size_bytes": 1024},
            "hidden": {"first_lba": 30, "last_lba": 33, "size_bytes": 1024},
            "oversize": {"first_lba": 40, "last_lba": 43, "size_bytes": 0x80000000},
        }
        with patch.object(j, "_dfu_context", return_value=(
                "1-1", [j.MARKER, "var", "rootfsA", "oversize"], TAG, "")), \
                patch.object(j, "_read_gpt_layout", return_value=layout):
            _, _, available = j.available_backup_partitions("1-1", "dfu-util")
        self.assertEqual(tuple(available), ("var", "rootfsA"))

    def test_backup_set_requests_only_selected_partitions(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary) / "set"
            layout = {name: {"first_lba": i * 10, "last_lba": i * 10 + 3,
                             "size_bytes": 4, "transfer": "partition"}
                      for i, name in enumerate(("var", "rootfsA", "services"), 1)}
            saved = {"status": "existing verified backup reused",
                     "image": str(Path(temporary) / "var.img"),
                     "sha256": "v" * 64,
                     "manifest": str(Path(temporary) / "var.json")}
            with patch.object(j, "available_backup_partitions", return_value=("1-1", TAG, layout)), \
                    patch.object(j, "backup_var", return_value=saved) as var_backup, \
                    patch.object(j, "_backup_partition_once") as other_backup:
                result = j.backup_partitions(("var",), "1-1", "dfu-util", directory)
            self.assertEqual(result["status"], "backup complete")
            self.assertEqual([item["name"] for item in result["partitions"]], ["var"])
            var_backup.assert_called_once()
            other_backup.assert_not_called()
            self.assertEqual(json.loads((directory / "backup-set.json").read_text())["status"],
                             "complete")

    def _backup_set(self, root):
        entries = []
        layout = {}
        for index, name in enumerate(("rootfsA", "services"), 1):
            directory = root / name
            directory.mkdir()
            image = directory / "partition.img"
            image.write_bytes(name[:4].encode())
            digest = hashlib.sha256(image.read_bytes()).hexdigest()
            saved_manifest = directory / "backup-manifest.json"
            saved_manifest.write_text(json.dumps({
                "kind": "jibo-partition-backup", "partition": name,
                "device_tag": TAG, "size_bytes": 4, "sha256": digest,
                "image": image.name}))
            extent = {"first_lba": index * 10, "last_lba": index * 10 + 3,
                      "size_bytes": 4, "transfer": "partition"}
            layout[name] = extent
            entries.append({"name": name, "first_lba": extent["first_lba"],
                            "last_lba": extent["last_lba"], "size_bytes": 4,
                            "image": str(image), "sha256": digest,
                            "backup_manifest": str(saved_manifest)})
        manifest = root / "backup-set.json"
        manifest.write_text(json.dumps({"kind": "jibo-partition-backup-set",
                                        "status": "complete", "device_tag": TAG,
                                        "partitions": entries}))
        return manifest, layout, entries

    def test_restore_checks_selected_images_then_writes_only_selected_partition(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            manifest, layout, entries = self._backup_set(root)
            with patch.object(j, "available_backup_partitions", return_value=("1-1", TAG, layout)), \
                    patch.object(j, "run_with_progress") as write, \
                    patch.object(j, "_upload_partition", return_value=entries[0]["sha256"]) as read:
                result = j.restore_partitions(manifest, ("rootfsA",), "1-1", "dfu-util",
                                              root / "operation", True)
            self.assertEqual(result["status"], "verified")
            self.assertEqual(result["partitions"], ["rootfsA"])
            write.assert_called_once()
            self.assertEqual(read.call_args.args[2], "rootfsA")

    def test_restore_rejects_other_robot_before_any_write(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            manifest, layout, _ = self._backup_set(root)
            with patch.object(j, "available_backup_partitions", return_value=(
                    "1-1", "serial-sha256:" + "b" * 64, layout)), \
                    patch.object(j, "run_with_progress") as write:
                with self.assertRaisesRegex(j.DfuError, "different robot"):
                    j.restore_partitions(manifest, ("rootfsA",), "1-1", "dfu-util",
                                         root / "operation", True)
            write.assert_not_called()

    def _j5b(self, root, robot_root=None):
        """A .j5b of rootfsA (with empty blocks) and services, as BEep saves it."""
        import jibo_j5b
        data = {"rootfsA": b"A" * 4096 + bytes(8192) + b"a" * 100, "services": b"S" * 1000}
        layout = {name: {"first_lba": i * 100, "last_lba": i * 100 + len(blob) // 512,
                         "size_bytes": len(blob), "transfer": "partition"}
                  for i, (name, blob) in enumerate(data.items(), 1)}
        path = (robot_root or root) / "Some-Robot" / "2026-12-19_10-00-00Z.j5b"
        writer = jibo_j5b.Writer(path, {"device_tag": TAG, "created_utc": "2026-12-19T10:00:00Z",
                                        "layout": [dict(extent, name=name) for name, extent in layout.items()]})
        for name, blob in data.items():
            writer.begin(name, len(blob))("data", 0, blob)
            writer.end()
        return writer.finish(robot_name="Some-Robot-Name"), layout, data

    def test_restore_from_a_j5b_unpacks_checks_and_writes_the_exact_bytes(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            path, layout, data = self._j5b(root)
            written = []
            def write(argv, **kwargs):
                written.append(Path(argv[argv.index("-D") + 1]).read_bytes())
            with patch.object(j, "available_backup_partitions", return_value=("1-1", TAG, layout)), \
                    patch.object(j, "run_with_progress", side_effect=write), \
                    patch.object(j, "_upload_partition",
                                 return_value=hashlib.sha256(data["rootfsA"]).hexdigest()):
                result = j.restore_partitions(path, ("rootfsA",), "1-1", "dfu-util", root / "operation", True)
            self.assertEqual(result["status"], "verified")
            self.assertEqual(written, [data["rootfsA"]])
            self.assertFalse(list((root / "operation").rglob("*.img")))  # the unpacked copy is removed
            # a different robot, or a damaged file, is refused before anything is written
            with patch.object(j, "available_backup_partitions", return_value=("1-1", "serial-sha256:" + "b" * 64, layout)), \
                    patch.object(j, "run_with_progress") as never:
                with self.assertRaisesRegex(j.DfuError, "different robot"):
                    j.restore_partitions(path, ("rootfsA",), "1-1", "dfu-util", root / "op2", True)
            raw = bytearray(path.read_bytes())
            raw[raw.index(b"a" * 100) + 5] ^= 1
            path.write_bytes(bytes(raw))
            with patch.object(j, "available_backup_partitions", return_value=("1-1", TAG, layout)), \
                    patch.object(j, "run_with_progress") as never:
                with self.assertRaisesRegex(j.DfuError, "rootfsA partition doesn't match its SHA-256. Nothing was written"):
                    j.restore_partitions(path, ("rootfsA",), "1-1", "dfu-util", root / "op3", True)
            never.assert_not_called()
            self.assertFalse(j.check_backup_set_files(path)["all_match"])

    def test_j5b_backups_are_listed_checked_and_deletable_next_to_backup_sets(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            path, _, _ = self._j5b(root, root)
            manifest, _, _ = self._backup_set(root)
            with patch.object(j, "BACKUP_ROOT", root):
                entries = j.saved_backups()
                entry = next(e for e in entries if e["layout"] == "j5b")
                self.assertEqual((entry["device_tag"], entry["state"], entry["restorable"], entry["robot_label"]),
                                 (TAG, "complete", True, "Some-Robot-Name"))
                self.assertEqual([p["name"] for p in entry["partitions"]], ["rootfsA", "services"])
                self.assertTrue(entry["every_partition"])
                self.assertLess(entry["stored_bytes"], entry["total_bytes"] + 4096)
                self.assertEqual(j.describe_backup_set(path)["manifest"], str(path))
                self.assertTrue(j.check_backup_set_files(path)["all_match"])
                self.assertEqual(j.delete_backup_set(path)["status"], "deleted")
                self.assertFalse(path.exists())
                self.assertTrue(manifest.exists())  # the older backup set beside it is untouched

    def test_a_personal_j5b_is_listed_and_checked_but_restored_only_by_beep(self):
        import jibo_j5b
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            path = root / "Some-Robot" / "personal.j5b"
            writer = jibo_j5b.Writer(path, {"device_tag": TAG, "layout": []})
            writer.begin("var", 4096)("data", 0, b"v" * 4096)
            writer.end()
            writer.begin_files("skills", ["/mfg"])
            writer.add_file({"path": "/mfg", "type": "dir", "mode": 0o755, "uid": 0, "gid": 0, "mtime": 1, "size": 0})
            writer.add_file({"path": "/mfg/c.json", "type": "file", "mode": 0o644, "uid": 0, "gid": 0, "mtime": 1,
                             "size": 6}, [b"cal-ok"])
            writer.finish()
            with patch.object(j, "BACKUP_ROOT", root):
                entry = next(e for e in j.saved_backups() if e["layout"] == "j5b")
            self.assertEqual((entry["personal"], entry["state"]), (True, "complete"))
            self.assertEqual([r["name"] for r in j.check_backup_set_files(path)["partitions"]], ["var", "skills files"])
            self.assertTrue(j.check_backup_set_files(path)["all_match"])
            raw = bytearray(path.read_bytes())
            raw[raw.index(b"cal-ok")] ^= 1
            path.write_bytes(bytes(raw))
            self.assertFalse(j.check_backup_set_files(path)["all_match"])
            with patch.object(j, "run_with_progress") as never:
                with self.assertRaisesRegex(j.DfuError, "personal backup.*BEep. No partition was written"):
                    j.restore_partitions(path, None, "1-1", "dfu-util", root / "op", True)
            never.assert_not_called()

    def _flash(self, root, data, confirm=True, backup_status="backup complete"):
        image = root / "custom.img"
        image.write_bytes(data)
        layout = {"rootfsA": {"first_lba": 10, "last_lba": 13, "size_bytes": 1024,
                              "transfer": "partition"}}
        digest = hashlib.sha256(data).hexdigest()
        with patch.object(j, "available_backup_partitions", return_value=("1-1", TAG, layout)), \
                patch.object(j, "backup_partitions", return_value={
                    "status": backup_status, "manifest": str(root / "b.json")}) as backup, \
                patch.object(j, "run_with_progress") as write, \
                patch.object(j, "_upload_partition", return_value=digest) as read:
            result = j.flash_images({"rootfsA": str(image)}, "1-1", "dfu-util",
                                    root / "operation", confirm)
        return result, backup, write, read

    def test_flash_backs_up_then_writes_and_reads_back_only_the_image_bytes(self):
        with tempfile.TemporaryDirectory() as temporary:
            result, backup, write, read = self._flash(Path(temporary), b"x" * 512)
            self.assertEqual(result["status"], "verified")
            backup.assert_called_once()
            write.assert_called_once()
            self.assertEqual(read.call_args.args[2:4], ("rootfsA", 512))
            self.assertEqual(read.call_args.args[5], 1024)

    def test_flash_refuses_bad_images_and_cancel_before_any_backup_or_write(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for data, message in ((b"x" * 1536, "larger than"), (b"x" * 100, "512-byte")):
                with self.assertRaisesRegex(j.DfuError, message):
                    self._flash(root, data)
            result, backup, write, _ = self._flash(root, b"x" * 512, confirm=False)
            self.assertEqual(result["status"], "cancelled")
            backup.assert_not_called()
            write.assert_not_called()
            with self.assertRaisesRegex(j.DfuError, "backup did not finish"):
                self._flash(root, b"x" * 512, backup_status="cancelled")

    PARTS = PARTS

    def _disk(self, root, parts=PARTS, cut=0):
        return make_disk(root, parts, cut)

    def _flash_disk(self, root, image, layout, live=None, confirm=True):
        written = {}
        def write(argv, **kwargs):
            written[argv[argv.index("-a") + 1]] = Path(argv[argv.index("-D") + 1]).read_bytes()
        def read(_tool, _port, name, size, _destination, *rest):
            return hashlib.sha256(written[name][:size]).hexdigest()
        with patch.object(j, "available_backup_partitions", return_value=("1-1", TAG, live or layout)), \
                patch.object(j, "backup_partitions", return_value={
                    "status": "backup complete", "manifest": str(root / "b.json")}) as backup, \
                patch.object(j, "_partition_transfer_argv",
                             side_effect=lambda tool, port, name, option, path, *a: ["-a", name, option, str(path)]), \
                patch.object(j, "run_with_progress", side_effect=write), \
                patch.object(j, "_upload_partition", side_effect=read):
            result = j.flash_disk_image(image, ("services", "rootfsB"), "1-1", "dfu-util",
                                        root / "operation", confirm)
        return result, backup, written

    def test_disk_image_is_split_by_its_gpt_and_only_chosen_partitions_are_written(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            image, layout = self._disk(root)
            self.assertEqual(j.disk_image_layout(image)["services"]["first_lba"],
                             layout["services"]["first_lba"])
            result, backup, written = self._flash_disk(root, image, layout)
            self.assertEqual(result["status"], "verified")
            backup.assert_called_once()
            self.assertEqual(written, {"services": b"s" * 8192, "rootfsB": b"r" * 4096})
            self.assertEqual(list((root / "operation").glob("*.img")), [], "split pieces are removed")

    def test_disk_image_refuses_moved_partitions_short_files_and_non_gpt_before_any_write(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            image, layout = self._disk(root)
            moved = {name: dict(extent) for name, extent in layout.items()}
            moved["services"]["first_lba"] += 1
            with self.assertRaisesRegex(j.DfuError, "different place"):
                self._flash_disk(root, image, layout, live=moved)
            parts = self.PARTS[:3] + (("var", 2048), ("skills", 2048), ("services", 8192))
            short, layout = self._disk(root, parts=parts, cut=512)
            with self.assertRaisesRegex(j.DfuError, "ends before"):
                self._flash_disk(root, short, layout)
            plain = root / "plain.img"
            plain.write_bytes(b"x" * 4096)
            self.assertIsNone(j.disk_image_layout(plain))
            with self.assertRaisesRegex(j.DfuError, "no partition table"):
                self._flash_disk(root, plain, layout)


if __name__ == "__main__":
    unittest.main()
