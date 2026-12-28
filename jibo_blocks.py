"""Changed-block writes for var, and slow mode (ShofEL's emmc_server payload) that can do them.

A var edit (mode, Wi-Fi, boot-screen status) changes a few dozen 4 KiB blocks of 128,000.
``write_changed_blocks`` writes only those: it first reads every block it will overwrite, plus the
ext4 superblock and the group descriptors and bitmaps of the groups it touches, and refuses unless
they match the reference image byte for byte; it keeps the original blocks as a rollback copy; and it
reads every written block back.

The RAM DFU loader's var alternative always writes from offset 0. A loader built with
firmware/block-rpc.patch lists ``jibo-block-v1`` and serves ``jibo_block_rpc.BlockRpc``: the fast
path, which compares SHA-256 hashes instead of reading blocks and writes with compare-and-write
(``write_var_edit`` picks it, or today's whole-var write without the marker). Otherwise this runs on
``ShofelEmmc``: raw eMMC sectors through ShofEL's emmc_server payload while Jibo is in RCM. That is
slow mode: about 1 MB/s for reads (estimate from the payload's own notes), but a changed-block write
is only a few dozen KiB.
"""
import hashlib
import json
import os
import re
import struct
import time
from pathlib import Path

import jibo_block_rpc

BLOCK = 4096
SECTOR = 512
GPT_SECTORS = 64
WRITE_UNITS = 256  # 1 MiB per write request
SLOW_READ_BYTES_PER_SECOND = 1_100_000  # estimate: emmc_server's 1-bit read speed from its notes


class BlockError(Exception):
    pass


# -- Which blocks changed, and which ones the change relies on -------------------------------------

def changed_blocks(reference, edited):
    """Indexes of the 4 KiB blocks that differ between two same-size images."""
    reference, edited = Path(reference), Path(edited)
    if reference.stat().st_size != edited.stat().st_size or reference.stat().st_size % BLOCK:
        raise BlockError("The edited image must be the same size as the original, in whole 4 KiB blocks.")
    changed, chunk = [], 256 * BLOCK
    with reference.open("rb") as a, edited.open("rb") as b:
        base = 0
        while True:
            left, right = a.read(chunk), b.read(chunk)
            if not left:
                return changed
            if left != right:
                changed += [base + i for i in range(len(left) // BLOCK)
                            if left[i * BLOCK:(i + 1) * BLOCK] != right[i * BLOCK:(i + 1) * BLOCK]]
            base += len(left) // BLOCK


def ranges(blocks):
    """Sorted block indexes as (first, count) runs."""
    runs = []
    for block in sorted(set(blocks)):
        if runs and runs[-1][0] + runs[-1][1] == block:
            runs[-1][1] += 1
        else:
            runs.append([block, 1])
    return [tuple(run) for run in runs]


def _has_super(group, sparse):
    if not sparse or group <= 1:
        return True
    for base in (3, 5, 7):
        power = base
        while power < group:
            power *= base
        if power == group:
            return True
    return False


def guard_blocks(image, changed):
    """4 KiB blocks holding the ext4 superblock and the descriptors and bitmaps of every group
    the changed blocks fall in (classic and META_BG descriptor layouts)."""
    with Path(image).open("rb") as stream:
        stream.seek(1024)
        sb = stream.read(1024)
        if len(sb) < 1024 or struct.unpack_from("<H", sb, 0x38)[0] != 0xEF53:
            raise BlockError("The var image has no ext4 superblock.")
        blocks_count = struct.unpack_from("<I", sb, 0x04)[0]
        first_data = struct.unpack_from("<I", sb, 0x14)[0]
        size = 1024 << struct.unpack_from("<I", sb, 0x18)[0]
        per_group = struct.unpack_from("<I", sb, 0x20)[0]
        ro_compat = struct.unpack_from("<I", sb, 0x64)[0]
        incompat = struct.unpack_from("<I", sb, 0x60)[0]
        wide = bool(incompat & 0x80)
        desc_size = struct.unpack_from("<H", sb, 0xFE)[0] if wide else 32
        first_meta_bg = struct.unpack_from("<I", sb, 0x104)[0]
        if size not in (1024, 2048, 4096) or not per_group or desc_size < 32 or blocks_count * size > stream.seek(0, 2):
            raise BlockError("The var image's ext4 superblock is not usable.")
        groups = (blocks_count - first_data + per_group - 1) // per_group
        per_block = size // desc_size
        sparse = bool(ro_compat & 0x1)

        def descriptor_block(group):
            meta = group // per_block
            if not incompat & 0x10 or meta < first_meta_bg:
                return first_data + 1 + meta
            first = meta * per_block
            return first_data + first * per_group + (1 if _has_super(first, sparse) else 0)

        unit = lambda fs_block: fs_block * size // BLOCK
        guard = {unit(1024 // size)}  # the 4 KiB block that holds the superblock
        touched = {(fs_block - first_data) // per_group
                   for block in changed for fs_block in range(block * BLOCK // size, ((block + 1) * BLOCK - 1) // size + 1)
                   if fs_block >= first_data}
        for group in sorted(g for g in touched if g < groups):
            where = descriptor_block(group)
            stream.seek(where * size + (group % per_block) * desc_size)
            desc = stream.read(desc_size)
            block_bitmap, inode_bitmap = struct.unpack_from("<II", desc, 0)
            if wide and desc_size >= 0x28:
                block_bitmap |= struct.unpack_from("<I", desc, 0x20)[0] << 32
                inode_bitmap |= struct.unpack_from("<I", desc, 0x24)[0] << 32
            guard |= {unit(where), unit(block_bitmap), unit(inode_bitmap)}
    return guard


# -- The write ------------------------------------------------------------------------------------

def unclean(first):
    """A partition's first 4 KiB block with its ext4 superblock marked "not clean, with errors". e2fsck then does its
    full check and BEep (2.3.3 and older too) won't edit it as it is; Jibo's kernel only warns and still mounts it."""
    block = bytearray(first)
    if not struct.unpack_from("<I", block, 1024 + 0x64)[0] & 0x400:  # metadata_csum (never on Jibo) covers this field
        struct.pack_into("<H", block, 1024 + 0x3A, 2)
    return bytes(block)


def replace_blocks(device, units, old, new, directory, log=None, partition=None):
    """Change 4 KiB blocks a filesystem already uses (old and new: unit -> bytes) so that a stop anywhere shows on
    Jibo himself and can be undone here: the originals are saved first, then the superblock is marked unclean, and the
    new, clean superblock goes last. The caller has just checked that Jibo holds old, and checks new afterwards, then
    calls finished(directory)."""
    units, directory = sorted(set(units) | {0}), Path(directory)
    rollback, digests = directory / "rollback-blocks.bin", []
    with rollback.open("wb") as out:
        for unit in units:
            out.write(old(unit))
            digests.append(hashlib.sha256(new(unit)).hexdigest())
        out.flush()
        os.fsync(out.fileno())
    record = directory / "rollback-blocks.json"
    with record.open("w") as out:  # last: from here on, blocks on Jibo may have changed
        json.dump({"block_size": BLOCK, "partition": partition, "blocks": units, "image": rollback.name,
                   "sha256": hashlib.sha256(rollback.read_bytes()).hexdigest(), "new": digests}, out)
        out.flush()
        os.fsync(out.fileno())
    write_marked(device, units, old(0), new, log)
    return rollback


def write_marked(device, units, first, new, log=None):
    """The writes of replace_blocks: block 0 (now: first) marked unclean, the other units, then new block 0."""
    device.write(0, unclean(first))
    done, progress = 0, _progress(log, "Wrote", len(units) * BLOCK)
    step = getattr(device, "write_units", WRITE_UNITS)  # a fast-write device takes bigger requests
    for start, count in ranges(u for u in units if u):
        for at in range(start, start + count, step):
            n = min(step, start + count - at)
            device.write(at * BLOCK, b"".join(new(u) for u in range(at, at + n)))
            done += n * BLOCK
            progress(done)
    device.write(0, new(0))
    progress(len(units) * BLOCK)


def finished(directory):
    """The change is on Jibo and checked: there is nothing left to undo."""
    (Path(directory) / "rollback-blocks.json").unlink()


def _progress_line(verb, done, total):
    """A line BEep's window turns into time left and speed ("Writing 12.0/300.0 MiB")."""
    return "{} {:.1f}/{:.1f} MiB".format(verb, done / 1048576, total / 1048576)


def _progress(log, verb, total):
    """progress(done): a progress line about once a second and at the end (every step on Jibo's storage says
    one, so BEep can show time left and speed), or nothing without log."""
    last = [time.monotonic()]

    def progress(done):
        now = time.monotonic()
        if log and (now - last[0] >= 1 or done >= total):
            last[0] = now
            log(_progress_line(verb, done, total))
    return progress


def _read_image(stream, first, count):
    stream.seek(first * BLOCK)
    return stream.read(count * BLOCK)


def _matches(device, image, first, count):
    """Whether the device's blocks equal the image's; by SHA-256 when the device can hash them."""
    expected = _read_image(image, first, count)
    if hasattr(device, "hashes"):
        return device.hashes(first * BLOCK, count) == [
            hashlib.sha256(expected[i * BLOCK:(i + 1) * BLOCK]).digest() for i in range(count)]
    return device.read(first * BLOCK, count * BLOCK) == expected


def write_var_edit(reference, edited, directory, dfu_listing, transport, whole_write, log=print):
    """Fast path for a var edit: changed blocks through the loader's block mailbox when it lists
    jibo-block-v1, else ``whole_write(edited)`` (today's whole-var write)."""
    if not jibo_block_rpc.available(dfu_listing):
        log("This loader has no block mailbox, so all of var is written.")
        return whole_write(edited)
    return write_changed_blocks(jibo_block_rpc.BlockRpc(transport, "var"), reference, edited, directory, log)


def write_changed_blocks(device, reference, edited, directory, log=print):
    """Write only the blocks that differ between reference and edited to device (read(offset, n) /
    write(offset, data), byte offsets inside the partition). Verified before and after; the original
    blocks are kept in directory as rollback-blocks.bin + rollback-blocks.json."""
    directory = Path(directory)
    changed = changed_blocks(reference, edited)
    if not changed:
        return {"status": "unchanged", "blocks": 0}
    checked = sorted(set(changed) | guard_blocks(reference, changed))
    log("Checking {} blocks on Jibo against the copy BEep edited…".format(len(checked)))
    record_path, record = directory / "block-write.json", {
        "block_size": BLOCK, "changed_blocks": changed, "checked_blocks": checked, "status": "checking"}
    record_path.write_text(json.dumps(record))
    with Path(reference).open("rb") as ref, Path(edited).open("rb") as new:
        progress, done = _progress(log, "Checked", len(checked) * BLOCK), 0
        for first, count in ranges(checked):
            done += count * BLOCK
            if not _matches(device, ref, first, count):
                record["status"] = "live blocks differ"
                record_path.write_text(json.dumps(record))
                raise BlockError("Jibo's storage doesn't match the copy BEep edited (block {}), so nothing "
                                 "was written. Run this step again to start from a fresh read.".format(first))
            progress(done)
        record["status"] = "write started"
        record_path.write_text(json.dumps(record))
        log("Writing {} changed blocks ({} KiB)…".format(len(changed), len(changed) * BLOCK // 1024))
        rollback = replace_blocks(device, changed, lambda u: _read_image(ref, u, 1), lambda u: _read_image(new, u, 1),
                                  directory, log, "var")
        log("Reading every written block back…")
        progress, done = _progress(log, "Checked", len(changed) * BLOCK), 0
        for first, count in ranges(changed):
            done += count * BLOCK
            if not _matches(device, new, first, count):
                record["status"] = "verification failed"
                record_path.write_text(json.dumps(record))
                raise BlockError("Block {} didn't read back as written. The original blocks are saved in {} "
                                 "so they can be put back.".format(first, rollback))
            progress(done)
    finished(directory)
    record["status"] = "verified"
    record_path.write_text(json.dumps(record))
    return {"status": "verified", "blocks": len(changed), "bytes": len(changed) * BLOCK,
            "rollback": str(rollback)}


# -- Slow mode: raw eMMC through ShofEL's emmc_server payload (Jibo stays in RCM) ----------------

def _chip_id(output):
    match = re.search(r"Chip ID:\s*((?:0x[0-9a-fA-F]{2}\s*){16})", output, flags=re.IGNORECASE)
    if not match:
        raise BlockError("ShofEL did not report Jibo's chip ID.")
    return bytes(int(value, 16) for value in re.findall(r"0x([0-9a-fA-F]{2})", match.group(1)))


class ShofelEmmc:
    """eMMC sectors through ``shofel2_t124 EMMC_READ/EMMC_WRITE`` (emmc_server.bin beside it).
    Each command runs the exploit again and Jibo drops back to RCM afterwards, so every command
    waits for him and checks it is still the same chip. ``base_sector`` makes offsets relative to a
    partition."""

    def __init__(self, api, port=None, wait=30.0):
        self.api, self.port, self.wait = api, port, wait
        self.executable = api._shofel_dfu_tool()
        payload = Path(self.executable).parent / "emmc_server.bin"
        if not payload.is_file() or not payload.stat().st_size:
            raise BlockError("Slow mode needs emmc_server.bin next to " + self.executable)
        self.chip_id, self.base_sector = None, 0

    @property
    def device_tag(self):
        return "tegra-chip-id-sha256:" + hashlib.sha256(self.chip_id).hexdigest()

    def _jibo(self):
        deadline = time.monotonic() + self.wait
        while True:
            found = [d for d in self.api.devices() if self.port is None or d["port"] == self.port]
            if len(found) == 1 and found[0]["state"] == "rcm":
                return found[0]["port"]
            if len(found) > 1:
                raise BlockError("More than one Jibo is plugged in. Unplug all but one.")
            if time.monotonic() >= deadline:
                raise BlockError("Jibo isn't in RCM mode on USB. Put him back in RCM mode and try again.")
            time.sleep(0.25)

    def command(self, args, label, timeout, **progress):
        self.port = self._jibo()
        output = self.api.run_with_progress([self.executable, "--usb-port-path", self.port] + list(args),
                                            timeout=timeout, label=label, cwd=str(Path(self.executable).parent),
                                            **progress)
        chip = _chip_id(output)
        if self.chip_id is None:
            self.chip_id = chip
        elif chip != self.chip_id:
            raise BlockError("A different Jibo answered on USB. Nothing more was done.")
        return output

    def read_to_file(self, sector, count, path, label):
        path = Path(path)
        path.unlink(missing_ok=True)
        timeout = 120 + count * SECTOR // 250_000
        try:
            self.command(["EMMC_READ", "0x{:x}".format(sector), "0x{:x}".format(count), str(path)], label, timeout,
                         progress_path=path, progress_size=count * SECTOR)
            if not path.is_file() or path.stat().st_size != count * SECTOR:
                raise BlockError("Slow mode read {} bytes; expected {}.".format(
                    path.stat().st_size if path.is_file() else 0, count * SECTOR))
        except Exception:
            path.unlink(missing_ok=True)
            raise
        return path

    def read_sectors(self, sector, count):
        temp = Path(self.api._new_operation_dir(prefix="slow-read")) / "read.bin"
        try:
            return self.read_to_file(sector, count, temp,
                                     "Reading {} KiB in slow mode".format(count * SECTOR // 1024)).read_bytes()
        finally:
            temp.unlink(missing_ok=True)
            temp.parent.rmdir()

    def read(self, offset, length):
        if offset % SECTOR or length % SECTOR or length <= 0:
            raise BlockError("Slow mode reads whole 512-byte sectors.")
        return self.read_sectors(self.base_sector + offset // SECTOR, length // SECTOR)

    def write(self, offset, data):
        if offset % SECTOR or len(data) % SECTOR or not data:
            raise BlockError("Slow mode writes whole 512-byte sectors.")
        temp = Path(self.api._new_operation_dir(prefix="slow-write")) / "write.bin"
        try:
            temp.write_bytes(data)
            self.command(["EMMC_WRITE", "0x{:x}".format(self.base_sector + offset // SECTOR), str(temp)],
                         "Writing {} KiB in slow mode".format(len(data) // 1024), 120 + len(data) // 50_000)
        finally:
            temp.unlink(missing_ok=True)
            temp.parent.rmdir()

    def layout(self, updates):
        """The robot's GPT, checked against the known Jibo partition sizes."""
        prefix = self.read_sectors(0, GPT_SECTORS)
        try:
            layout = updates.parse_gpt_layout_prefix(prefix)
        except updates.UpdateError as exc:
            raise BlockError("Could not read Jibo's partition table: " + str(exc)) from exc
        for name, expected in updates.KNOWN_CAPACITIES.items():
            if name not in layout or layout[name]["size_bytes"] != expected:
                raise BlockError("Jibo's partition table doesn't look like a Jibo's ({}). Nothing was read.".format(name))
        if "skills" not in layout:
            raise BlockError("Jibo's partition table has no skills partition. Nothing was read.")
        return layout
