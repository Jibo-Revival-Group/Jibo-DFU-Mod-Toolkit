"""Changed-block writes (jibo_blocks) against a fake loader, and slow mode's ShofEL commands with a fake host.
cd tests && PYTHONPATH=.. python3 -m unittest test_blocks"""
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import jibo_blocks as blocks
import jibo_images as images
import jibo_updates as updates
from test_shofel_transport import make_gpt_prefix

EXT4_TOOLS = all(shutil.which(tool) for tool in ("mke2fs", "debugfs", "e2fsck", "dumpe2fs"))


class FakeDevice:
    """A partition in memory, like the loader would see it; records every read and write."""

    def __init__(self, data, drop_writes=False):
        self.data, self.drop_writes, self.events = bytearray(data), drop_writes, []

    def read(self, offset, length):
        self.events.append(("read", offset, length))
        return bytes(self.data[offset:offset + length])

    def write(self, offset, data):
        self.events.append(("write", offset, len(data)))
        if not self.drop_writes:
            self.data[offset:offset + len(data)] = data


def make_var(path, *features):
    with path.open("wb") as stream:
        stream.truncate(24 * 1024 * 1024)
    subprocess.run(["mke2fs", "-F", "-q", "-t", "ext4", "-b", "1024", "-g", "1024", *features, str(path)],
                   check=True, capture_output=True)
    images._run_debugfs(path, "mkdir /jibo", writable=True)
    local = path.with_suffix(".mode")
    local.write_bytes(b'{"mode":"normal"}\n')
    images._run_debugfs(path, "write " + str(local) + " " + images.VAR_MODE_PATH, writable=True)


def dumpe2fs_groups(image):
    """{group: (primary descriptor block, block bitmap, inode bitmap)} as dumpe2fs reports them (1 KiB blocks)."""
    text = subprocess.run(["dumpe2fs", str(image)], check=True, capture_output=True, text=True).stdout
    found = {}
    for number, body in re.findall(r"^Group (\d+): (.*?)(?=^Group |\Z)", text, flags=re.M | re.S):
        desc = re.search(r"[Dd]escriptors? at (\d+)", body)
        found[int(number)] = [int(desc.group(1)) if desc else None,
                              int(re.search(r"Block bitmap at (\d+)", body).group(1)),
                              int(re.search(r"Inode bitmap at (\d+)", body).group(1))]
    return found


@unittest.skipUnless(EXT4_TOOLS, "ext4 tools are required")
class ChangedBlockTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.work = Path(self.temp.name)

    def edited_pair(self, *features):
        reference, edited = self.work / "var.img", self.work / "edited.img"
        reference.unlink(missing_ok=True)
        edited.unlink(missing_ok=True)
        make_var(reference, *features)
        images.edit_mode(reference, edited, "int-developer")
        return reference, edited

    def test_only_the_changed_blocks_are_written_after_the_live_blocks_match(self):
        reference, edited = self.edited_pair()
        changed = blocks.changed_blocks(reference, edited)
        self.assertTrue(0 < len(changed) < 64, changed)
        device = FakeDevice(reference.read_bytes())
        result = blocks.write_changed_blocks(device, reference, edited, self.work, log=lambda line: None)
        self.assertEqual(result["status"], "verified")
        self.assertEqual(bytes(device.data), edited.read_bytes())
        written = sorted(offset // blocks.BLOCK + i for kind, offset, length in device.events if kind == "write"
                         for i in range(length // blocks.BLOCK))
        self.assertEqual(written, sorted(changed + [0]))  # block 0 twice: first marked unclean, at the end the new one
        # every read before the first write is a check, and every written block is read back after
        first_write = next(i for i, event in enumerate(device.events) if event[0] == "write")
        self.assertTrue(all(kind == "read" for kind, *_ in device.events[:first_write]))
        reads_after = [(o, n) for kind, o, n in device.events[first_write:] if kind == "read"]
        self.assertEqual(reads_after, [(first * 4096, count * 4096) for first, count in blocks.ranges(changed)])
        # the rollback copy holds exactly the original bytes of the changed blocks
        original = reference.read_bytes()
        self.assertEqual((self.work / "rollback-blocks.bin").read_bytes(),
                         b"".join(original[b * 4096:(b + 1) * 4096] for b in changed))

    def test_guard_has_the_superblock_and_each_groups_descriptor_and_bitmaps(self):
        # 1 KiB blocks, 1024 per group: 4 KiB block 256*g + 1 lies wholly in group g. Jibo's var is
        # META_BG without 64bit (32-byte descriptors, 32 per block).
        for features, per_block in (((), 16), (("-O", "meta_bg,^resize_inode"), 16),
                                    (("-O", "meta_bg,^resize_inode,^64bit"), 32)):
            with self.subTest(features=features):
                reference = self.work / "var.img"
                reference.unlink(missing_ok=True)
                make_var(reference, *features)
                groups = dumpe2fs_groups(reference)
                for group, (_, block_bitmap, inode_bitmap) in groups.items():
                    if features:  # META_BG: the primary copy sits in the first group of each meta group
                        descriptor = groups[group // per_block * per_block][0]
                    else:
                        descriptor = groups[0][0] + group // per_block
                    guard = blocks.guard_blocks(reference, [256 * group + 1])
                    self.assertEqual(guard, {0, descriptor // 4, block_bitmap // 4, inode_bitmap // 4}, group)

    def test_a_live_block_that_differs_stops_before_any_write(self):
        reference, edited = self.edited_pair()
        changed = blocks.changed_blocks(reference, edited)
        live = bytearray(reference.read_bytes())
        untouched = max(blocks.guard_blocks(reference, changed) - set(changed))  # a bitmap or descriptor block
        live[untouched * 4096] ^= 0xFF
        device = FakeDevice(live)
        with self.assertRaisesRegex(blocks.BlockError, "nothing was written"):
            blocks.write_changed_blocks(device, reference, edited, self.work, log=lambda line: None)
        self.assertFalse([e for e in device.events if e[0] == "write"])
        self.assertFalse((self.work / "rollback-blocks.bin").exists())

    def test_a_bad_readback_fails_and_keeps_the_rollback_copy(self):
        reference, edited = self.edited_pair()
        device = FakeDevice(reference.read_bytes(), drop_writes=True)
        with self.assertRaisesRegex(blocks.BlockError, "didn't read back"):
            blocks.write_changed_blocks(device, reference, edited, self.work, log=lambda line: None)
        self.assertTrue((self.work / "rollback-blocks.bin").is_file())

    def test_an_identical_copy_writes_nothing(self):
        reference = self.work / "var.img"
        make_var(reference)
        device = FakeDevice(reference.read_bytes())
        self.assertEqual(blocks.write_changed_blocks(device, reference, reference, self.work)["status"], "unchanged")
        self.assertEqual(device.events, [])


class FakeShofelApi:
    """jibo_dfu's surface that ShofelEmmc uses, with an eMMC in memory behind a fake ShofEL host."""
    CHIP = "Chip ID: " + " ".join("0x%02x" % i for i in range(16))

    def __init__(self, root, disk):
        self.root, self.disk, self.argv, self.chip = Path(root), bytearray(disk), [], self.CHIP
        tools = self.root / "tools"
        tools.mkdir()
        for name in ("shofel2_t124", "emmc_server.bin"):
            (tools / name).write_bytes(b"x")
        self.state = "rcm"

    def _shofel_dfu_tool(self):
        return str(self.root / "tools" / "shofel2_t124")

    def devices(self):
        return [{"port": "1-2", "state": self.state}]

    def _new_operation_dir(self, out=None, prefix="x"):
        return Path(tempfile.mkdtemp(prefix=prefix, dir=self.root))

    def run_with_progress(self, argv, timeout, label, cwd=None, progress_path=None, progress_size=None):
        self.argv.append(argv[1:4])
        if argv[3] == "EMMC_READ":
            assert (Path(progress_path), progress_size) == (Path(argv[6]), int(argv[5], 16) * 512)
        if argv[3] == "EMMC_READ":
            start, count = int(argv[4], 16), int(argv[5], 16)
            Path(argv[6]).write_bytes(bytes(self.disk[start * 512:(start + count) * 512]))
        else:
            start, data = int(argv[4], 16), Path(argv[5]).read_bytes()
            self.disk[start * 512:start * 512 + len(data)] = data
        return "Reading...\n" + self.chip + "\n"


class SlowModeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)

    def test_reads_and_writes_are_sectors_relative_to_the_partition_on_the_same_chip(self):
        api = FakeShofelApi(self.temp.name, bytes(range(256)) * 64)
        emmc = blocks.ShofelEmmc(api)
        emmc.base_sector = 4
        self.assertEqual(emmc.read(512, 1024), bytes(api.disk[2560:3584]))
        emmc.write(0, b"\xAA" * 512)
        self.assertEqual(bytes(api.disk[2048:2560]), b"\xAA" * 512)
        self.assertEqual(api.argv, [["--usb-port-path", "1-2", "EMMC_READ"], ["--usb-port-path", "1-2", "EMMC_WRITE"]])
        self.assertTrue(emmc.device_tag.startswith("tegra-chip-id-sha256:"))
        self.assertEqual(sorted(p.name for p in Path(self.temp.name).iterdir()), ["tools"])  # temp files gone
        api.chip = api.CHIP.replace("0x0f", "0x10")
        with self.assertRaisesRegex(blocks.BlockError, "different Jibo"):
            emmc.read(0, 512)

    def test_slow_mode_needs_rcm_and_its_payload(self):
        api = FakeShofelApi(self.temp.name, bytes(4096))
        api.state = "dfu"
        with self.assertRaisesRegex(blocks.BlockError, "RCM mode"):
            blocks.ShofelEmmc(api, wait=0).read(0, 512)
        (Path(self.temp.name) / "tools" / "emmc_server.bin").unlink()
        with self.assertRaisesRegex(blocks.BlockError, "emmc_server.bin"):
            blocks.ShofelEmmc(api)

    def test_the_partition_table_is_read_from_sector_zero_and_checked(self):
        prefix = make_gpt_prefix()
        api = FakeShofelApi(self.temp.name, prefix + bytes(64 * 512 - len(prefix)))
        emmc = blocks.ShofelEmmc(api)
        emmc.base_sector = 99
        layout = emmc.layout(updates)
        self.assertEqual(layout["var"]["size_bytes"], 524_288_000)
        api.disk[512] ^= 1
        with self.assertRaisesRegex(blocks.BlockError, "partition table"):
            emmc.layout(updates)


if __name__ == "__main__":
    unittest.main()
