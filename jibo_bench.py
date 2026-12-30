"""Mod Jibo's USB install of 5x1 (used by BEep): BEnch's system onto both root filesystem slots (rootfsA/B),
BEnch's services onto the services partition (/usr/local), BEam's
skills onto a never-set-up Jibo's skills partition (/opt), and the var edit that points him at BEaker
for his software update. Every partition write is changed 4 KiB blocks only: checked before, and
checked again (as SHA-256 per block) after.

A block device is anything with read(offset, length), write(offset, data) and hashes(offset, count)
-> SHA-256 per 4 KiB block, offsets inside one partition: the RAM loader's block mailbox
(jibo_block_rpc), or ReadHashes(ShofelEmmc) in slow mode.

Memories, photos and every other file stay: var is edited file by file on a copy of Jibo's own var,
and the skills partition is edited in a sparse local copy that holds only the blocks the edit reads
(superblock, group descriptors, bitmaps, and the inodes, directories and extent blocks it touches).
"""
import hashlib
import json
import os
import re
import shutil
import struct
import subprocess
import tarfile
import uuid
from pathlib import Path

import jibo_images as images
from jibo_blocks import WRITE_UNITS, _has_super, _progress, finished, ranges, replace_blocks, unclean, write_marked

BLOCK = 4096
ZERO = bytes(BLOCK)
SERVICES_SIZE = 2_097_152_000
ROOTFS_SIZE = 1_048_576_000  # each of rootfsA and rootfsB
SLOTS = ("rootfsA", "rootfsB")
FEATURES = "none,has_journal,dir_index,extent,uninit_bg"  # exactly the stock 13.0.0 images' set
OTA_ENDPOINT = "http://joap.5x1.com:80"  # BEaker; the same endpoint PM writes (keys kept)
CREDENTIALS = "/jibo/credentials.json"  # /var/jibo/credentials.json
OTA_QUEUE = "/jibo/ota.json"  # a queued update the stock updater would resume at boot
HOSTS = "/etc/hosts"  # /var/etc/hosts: the root filesystem's /etc/hosts is a link to it
# Phoenix's repoint scripts map <region>.jibo.com to the Phoenix server in a marked block and comment out older
# entries for those names with this prefix; left in place, stock cloud calls would still reach that server.
PHOENIX_BLOCK = re.compile(rb"^# >>> phoenix-repoint >>>[^\n]*\n(?:.*\n)*?# <<< phoenix-repoint <<<[^\n]*(?:\n|$)", re.M)
PHOENIX_SUPERSEDED = re.compile(rb"^# superseded by phoenix-repoint: ", re.M)
SKILLS_ROOT = "/jibo/Jibo/Skills"  # /opt/jibo/Jibo/Skills: the skills partition is mounted on /opt
BEAM = ("@be/be", "jibo-tbd", "oobe-config", "jibo-diagnostics", "fin-goods-test")  # BEaker subsystem = folder


class BenchError(Exception):
    pass


class Damaged(BenchError):
    """The filesystem wasn't shut down cleanly or has errors: e2fsck has to put it right before an edit."""


def _digest(value):
    return bytes.fromhex(value) if isinstance(value, str) else bytes(value)


def _sha(data):
    return hashlib.sha256(data).digest()


class ReadHashes:
    """hashes() for a device that can only read (slow mode). Asks for small spans: every read costs."""
    window = 64

    def __init__(self, device):
        self.device = device

    def read(self, offset, length):
        return self.device.read(offset, length)

    def write(self, offset, data):
        return self.device.write(offset, data)

    def hashes(self, offset, count):
        data = self.device.read(offset, count * BLOCK)
        return [_sha(data[i * BLOCK:(i + 1) * BLOCK]) for i in range(count)]


class FileSource:
    """read(offset, length) from a partition image (a backup, or an image BEep built)."""

    def __init__(self, path):
        self.path = Path(path)

    def read(self, offset, length):
        with self.path.open("rb") as stream:
            stream.seek(offset)
            return stream.read(length)


# -- Just enough ext4 ----------------------------------------------------------------------------

def _sparse(stream):
    """Mark a new file sparse on Windows (elsewhere files are sparse anyway). Otherwise NTFS writes zeros up to
    every far offset written, ~11 GB for skills, again after every reset. Best effort: not sparse still works."""
    if os.name == "nt":
        import ctypes
        import msvcrt
        ctypes.windll.kernel32.DeviceIoControl(ctypes.c_void_p(msvcrt.get_osfhandle(stream.fileno())), 0x900C4,  # FSCTL_SET_SPARSE
                                               None, 0, None, 0, ctypes.byref(ctypes.c_ulong()), None)


class Ext4:
    """An ext4 partition read 4 KiB unit by unit through read(offset, length). Every unit read is kept
    (self.units, the original bytes) and, when image is given, also put into that sparse local image."""

    def __init__(self, read, size, image=None):
        self._read, self.size, self.units, self.image = read, size, {}, image and Path(image)
        if self.image:
            with self.image.open("wb") as stream:
                _sparse(stream)
                stream.truncate(size)
        sb = self.get(1024, 1024)
        if struct.unpack_from("<H", sb, 0x38)[0] != 0xEF53:
            raise BenchError("This partition has no ext4 filesystem.")
        (self.inodes_count, blocks_lo) = struct.unpack_from("<II", sb, 0)
        self.first_data, log_size = struct.unpack_from("<II", sb, 0x14)
        self.per_group, = struct.unpack_from("<I", sb, 0x20)
        self.inodes_per_group, = struct.unpack_from("<I", sb, 0x28)
        self.state, = struct.unpack_from("<H", sb, 0x3A)
        self.inode_size = struct.unpack_from("<H", sb, 0x58)[0] if struct.unpack_from("<I", sb, 0x4C)[0] else 128
        self.compat, self.incompat, self.ro_compat = struct.unpack_from("<III", sb, 0x5C)
        self.reserved_gdt, = struct.unpack_from("<H", sb, 0xCE)
        self.last_orphan, = struct.unpack_from("<I", sb, 0xE8)
        wide = bool(self.incompat & 0x80)
        self.desc_size = struct.unpack_from("<H", sb, 0xFE)[0] if wide else 32
        self.blocks_count = blocks_lo | (struct.unpack_from("<I", sb, 0x150)[0] << 32 if wide else 0)
        self.bs = 1024 << log_size
        if self.bs > BLOCK or not self.per_group or self.desc_size < 32 or self.blocks_count * self.bs > size:
            raise BenchError("This partition's ext4 filesystem has a layout BEep doesn't know.")
        self.groups = (self.blocks_count - self.first_data + self.per_group - 1) // self.per_group
        self.gdt_blocks = -(-self.groups * self.desc_size // self.bs)
        self.per_desc_block = self.bs // self.desc_size
        if self.incompat & 0x10:  # META_BG: only the first descriptor blocks sit after the superblock (see _descriptors)
            self.gdt_blocks = min(self.gdt_blocks, struct.unpack_from("<I", sb, 0x104)[0])
        self.itable_blocks = -(-self.inodes_per_group * self.inode_size // self.bs)

    # reading
    def _inside(self, index):
        if not 0 <= index < self.size // BLOCK:  # a damaged pointer; the read behind it could do anything
            raise BenchError("The list of files points outside this partition, so BEep won't edit it.")

    def unit(self, index):
        if index not in self.units:
            self._inside(index)
            first = index - index % 16  # 64 KiB at a time: inode tables and directories cluster
            count = min(16, self.size // BLOCK - first)
            data = self._read(first * BLOCK, count * BLOCK)
            if len(data) != count * BLOCK:
                raise BenchError("Reading Jibo's partition returned {} bytes; expected {}.".format(len(data), count * BLOCK))
            new = [first + i for i in range(count) if first + i not in self.units]
            for unit in new:
                self.units[unit] = data[(unit - first) * BLOCK:(unit - first + 1) * BLOCK]
            self._mirror(new)
        return self.units[index]

    def prefetch(self, indexes, most=16384):
        """Read units a run at a time (at most 64 MiB a request): one request per unit costs ~0.2 s on Windows,
        and debugfs can touch a few hundred thousand units BEep hadn't read."""
        new = []
        for first, count in ranges(u for u in indexes if u not in self.units):
            self._inside(first)
            self._inside(first + count - 1)
            for start in range(first, first + count, most):
                n = min(most, first + count - start)
                data = self._read(start * BLOCK, n * BLOCK)
                if len(data) != n * BLOCK:
                    raise BenchError("Reading Jibo's partition returned {} bytes; expected {}.".format(len(data), n * BLOCK))
                for i in range(n):
                    self.units[start + i] = data[i * BLOCK:(i + 1) * BLOCK]
                new += range(start, start + n)
        self._mirror(new)

    def _mirror(self, indexes):
        if self.image:  # one open per batch: on Windows each open and close is slow (Defender looks at it)
            with self.image.open("r+b") as stream:
                for index in indexes:
                    stream.seek(index * BLOCK)
                    stream.write(self.units[index])

    def get(self, offset, length):
        first, last = offset // BLOCK, (offset + length - 1) // BLOCK
        data = b"".join(self.unit(u) for u in range(first, last + 1))
        return data[offset - first * BLOCK:offset - first * BLOCK + length]

    def block(self, number):
        return self.get(number * self.bs, self.bs)

    def _super(self, index):
        return _has_super(index, bool(self.ro_compat & 0x1))

    def _descriptors(self, index):
        """The block holding group index's descriptor: after the superblock, or with META_BG (some Jibos' factory
        partitions) in the first group of its own run of groups."""
        run = index // self.per_desc_block
        if not self.incompat & 0x10 or run < self.gdt_blocks:
            return self.first_data + 1 + run
        first = run * self.per_desc_block
        return self.first_data + first * self.per_group + self._super(first)

    def group(self, index):
        desc = self.get(self._descriptors(index) * self.bs + index % self.per_desc_block * self.desc_size, self.desc_size)
        block_bitmap, inode_bitmap, inode_table = struct.unpack_from("<III", desc, 0)
        if self.desc_size >= 64:
            hi = struct.unpack_from("<III", desc, 0x20)
            block_bitmap, inode_bitmap, inode_table = (lo | h << 32 for lo, h in zip(
                (block_bitmap, inode_bitmap, inode_table), hi))
        return block_bitmap, inode_bitmap, inode_table, struct.unpack_from("<H", desc, 0x12)[0]

    def allocated(self):
        """The 4 KiB units holding any block the filesystem uses, its own metadata included."""
        used = {0}  # the boot sector and superblock
        unit = lambda number: number * self.bs // BLOCK
        for index in range(self.groups):
            block_bitmap, inode_bitmap, inode_table, flags = self.group(index)
            start = self.first_data + index * self.per_group
            meta = [block_bitmap, inode_bitmap, *range(inode_table, inode_table + self.itable_blocks)]
            if self._super(index):
                meta += range(start, start + 1 + self.gdt_blocks + self.reserved_gdt)
            if self.incompat & 0x10 and index // self.per_desc_block >= self.gdt_blocks and \
                    index % self.per_desc_block in (0, 1, self.per_desc_block - 1):  # a run's descriptors and their two copies
                meta.append(start + self._super(index))
            used.update(unit(b) for b in meta)
            if flags & 0x2:  # BLOCK_UNINIT: only its metadata is in use
                continue
            bitmap = self.block(block_bitmap)
            count = min(self.per_group, self.blocks_count - start)
            for byte_index, byte in enumerate(bitmap[:(count + 7) // 8]):
                if byte:
                    used.update(unit(start + byte_index * 8 + bit) for bit in range(8)
                                if byte >> bit & 1 and byte_index * 8 + bit < count)
        return used

    def inode(self, number):
        group, index = divmod(number - 1, self.inodes_per_group)
        return self.get(self.group(group)[2] * self.bs + index * self.inode_size, self.inode_size)

    def blocks(self, raw):
        """A file's or folder's data blocks; reads (and so keeps) its extent tree or indirect blocks."""
        flags, = struct.unpack_from("<I", raw, 0x20)
        if flags & 0x10000000:  # inline data
            return []
        if flags & 0x80000:
            return self._extents(raw[0x28:0x28 + 60])
        pointers = struct.unpack_from("<15I", raw, 0x28)
        found = [p for p in pointers[:12] if p]
        for depth, pointer in zip((1, 2, 3), pointers[12:]):
            found += self._indirect(pointer, depth)
        return found

    def _indirect(self, pointer, depth):
        if not pointer:
            return []
        pointers = struct.unpack("<{}I".format(self.bs // 4), self.block(pointer))
        if depth == 1:
            return [p for p in pointers if p]
        return [b for p in pointers if p for b in self._indirect(p, depth - 1)]

    def _extents(self, node):
        magic, entries, _, depth = struct.unpack_from("<HHHH", node, 0)
        if magic != 0xF30A:
            raise BenchError("A file on Jibo has a damaged extent tree, so BEep won't edit this partition.")
        found = []
        for i in range(entries):
            if depth:
                _, lo, hi = struct.unpack_from("<IIH", node, 12 + 12 * i)
                found += self._extents(self.block(hi << 32 | lo))
            else:
                _, length, hi, lo = struct.unpack_from("<IHHI", node, 12 + 12 * i)
                start = hi << 32 | lo
                found += range(start, start + (length - 32768 if length > 32768 else length))
        return found

    def entries(self, raw):
        found = []
        for number in self.blocks(raw):
            data, pos = self.block(number), 0
            while pos + 8 <= len(data):
                # One length byte, like the kernel: without filetype the next byte can be left over from a reused block.
                ino, rec_len, name_len = struct.unpack_from("<IHB", data, pos)
                if rec_len < 8:
                    raise BenchError("A folder on Jibo is damaged, so BEep won't edit this partition.")
                name = data[pos + 8:pos + 8 + name_len]
                if ino and name not in (b".", b".."):
                    found.append((name.decode("utf-8", "surrogateescape"), ino))
                pos += rec_len
        return found

    def lookup(self, path):
        number = 2
        for part in path.strip("/").split("/"):
            number = dict(self.entries(self.inode(number))).get(part)
            if number is None:
                return None
        return number

    def removal(self, path):
        """debugfs commands that delete path and everything under it (children first). Reads every
        inode, folder block, extent/indirect block and attribute block the deletion touches."""
        number, commands = self.lookup(path), []

        def visit(where, ino):
            if "\n" in where:
                raise BenchError("A file name on Jibo has a line break, so BEep won't edit this partition.")
            raw = self.inode(ino)
            acl = struct.unpack_from("<I", raw, 0x68)[0] | struct.unpack_from("<H", raw, 0x76)[0] << 32
            if acl:
                self.block(acl)
            kind = struct.unpack_from("<H", raw, 0)[0] & 0xF000
            if kind == 0x4000:
                for name, child in self.entries(raw):
                    visit(where + "/" + name, child)
                commands.append("rmdir " + _q(where))
                return
            if kind == 0x8000 or (kind == 0xA000 and struct.unpack_from("<I", raw, 0x20)[0] & 0x80000):
                self.blocks(raw)
            commands.append("rm " + _q(where))

        if number is not None:
            visit(path, number)
        return commands

    def editable(self):
        """Refuse a filesystem that isn't cleanly unmounted or uses features this edit doesn't handle."""
        if not self.state & 1 or self.state & 2 or self.incompat & 0x4 or self.last_orphan:
            raise Damaged("Jibo's skills partition wasn't shut down cleanly, so BEep won't edit it.")
        if self.incompat & ~(0x2 | 0x10 | 0x40 | 0x80 | 0x200):
            raise BenchError("Jibo's skills partition uses ext4 features BEep doesn't edit.")

    def metadata(self):
        """Read everything e2fsck looks at (inode tables, folders, extent, link and attribute blocks), so a check of
        the sparse image says the same as a check of the partition."""
        self.allocated()  # group descriptors and bitmaps
        tables, units = [], set()
        for index in range(self.groups):
            _, _, table, flags = self.group(index)
            if not flags & 0x1:  # INODE_UNINIT: nobody reads that table
                tables.append((index, table))
                units.update(range(table * self.bs // BLOCK, -(-(table + self.itable_blocks) * self.bs // BLOCK)))
        self.prefetch(units)
        free = bytes(self.inode_size)
        for index, table in tables:
            data = self.get(table * self.bs, self.itable_blocks * self.bs)
            for at in range(0, self.inodes_per_group * self.inode_size, self.inode_size):
                raw = data[at:at + self.inode_size]
                if raw == free or not raw[0x1A:0x1C].strip(b"\0"):  # no links: not in use
                    continue
                if struct.unpack_from("<I", raw, 0x68)[0]:
                    self.block(struct.unpack_from("<I", raw, 0x68)[0])
                kind, slow_link = raw[1] >> 4, raw[0x1C:0x20].strip(b"\0")
                if kind in (4, 8) or (kind == 10 and slow_link):
                    blocks = self.blocks(raw)
                    # A file's data doesn't matter to e2fsck, but the journal (inode 8) starts with a header it reads.
                    if kind != 8 or index * self.inodes_per_group + at // self.inode_size + 1 == 8:
                        self.prefetch({b * self.bs // BLOCK for b in (blocks if kind != 8 else blocks[:1])})

    def healthy(self):
        """Raise Damaged unless e2fsck finds nothing wrong, whatever the superblock says: up to BEep 2.3.3, a Mod that
        stopped halfway and the next one could leave a damaged filesystem marked clean."""
        self.editable()
        try:
            self.metadata()
            images._check_ext4(self.image)
        except (BenchError, images.ImageError, struct.error, IndexError, ValueError, RecursionError) as exc:
            raise Damaged("The list of files on this part of Jibo's storage has errors, so BEep won't edit it as it "
                          "is.\n\nDetails: " + str(exc)) from exc

    def reset(self):
        """The local image back to exactly the units read from Jibo (zeros elsewhere)."""
        with self.image.open("r+b") as stream:
            stream.truncate(0)
            stream.truncate(self.size)
        self._mirror(self.units)

    def changed(self):
        """Units of the local image that differ from what was read (unread units: from zeros)."""
        found, chunk, read_chunks = [], 256, {u // 256 for u in self.units}
        empty = bytes(chunk * BLOCK)
        with self.image.open("rb") as stream:
            for base in range(0, self.size // BLOCK, chunk):
                data = stream.read(chunk * BLOCK)
                if base // chunk not in read_chunks and data == empty[:len(data)]:
                    continue
                found += [base + i for i in range(len(data) // BLOCK)
                          if data[i * BLOCK:(i + 1) * BLOCK] != self.units.get(base + i, ZERO)]
        return found


def _q(path):
    return '"' + path.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _env():
    # One fixed clock for mke2fs/debugfs, so building the same package twice gives the same blocks
    # and a second Mod Jibo run writes nothing new.
    return dict(os.environ, E2FSPROGS_FAKE_TIME="1546300800")


def _tool(name):
    found = shutil.which(name)
    if not found:
        raise BenchError("BEep is missing its " + name + " tool. Reinstall BEep and try again.")
    return found


def _debugfs(image, lines, work):
    """Many debugfs commands in one process. debugfs -f exits 0 even when a command fails, so any
    stderr line other than its banner is an error."""
    script = Path(work) / "edit.debugfs"
    script.write_text("\n".join(lines) + "\n", encoding="utf-8", errors="surrogateescape")
    try:
        run = subprocess.run([_tool("debugfs"), "-w", "-f", images._host_path(script), images._host_path(image)],
                             capture_output=True, text=True, errors="replace", timeout=7200, env=_env())
    finally:
        script.unlink(missing_ok=True)
    problems = [line for line in run.stderr.splitlines() if line.strip() and not line.startswith("debugfs ")]
    if run.returncode or problems:
        raise BenchError("Couldn't build the new files: " + " / ".join(problems[-3:] or [run.stdout[-300:]]))


# -- BEaker packages -----------------------------------------------------------------------------

def _name(raw):
    while raw.startswith("./"):
        raw = raw[2:]
    name = raw.strip("/")
    if name in ("", "."):
        return ""
    if any(part in ("", ".", "..") for part in name.split("/")) or "\n" in name:
        raise BenchError("The package has an unsafe path: " + raw)
    return name


def package_entries(package, work):
    """A BEaker package's filesystem.tar.bz2 as a list of (kind, name, mode, uid, gid, extra). Regular
    files are unpacked into work as numbered files, so names, owners and links never touch this
    computer's own disk (which may be Windows)."""
    work = Path(work)
    work.mkdir(parents=True, exist_ok=True)
    entries, unpacked = [], {}
    with tarfile.open(package) as outer:
        member = next((m for m in outer.getmembers() if _name(m.name) == "filesystem.tar.bz2"), None)
        if member is None:
            raise BenchError(Path(package).name + " isn't a Jibo update package (no filesystem.tar.bz2).")
        with tarfile.open(fileobj=outer.extractfile(member), mode="r|*") as inner:  # xz since 5x1 3.3.0, still under the .bz2 name
            for index, item in enumerate(inner):
                name = _name(item.name)
                if not name:
                    continue
                if item.isdir():
                    entries.append(("dir", name, item.mode, item.uid, item.gid, None))
                elif item.isreg():
                    local = work / str(index)
                    with inner.extractfile(item) as source, local.open("wb") as out:
                        shutil.copyfileobj(source, out, 1 << 20)
                    unpacked[name] = local
                    entries.append(("file", name, item.mode, item.uid, item.gid, local))
                elif item.islnk():  # shortcut: a hard link becomes a copy; fine for these packages
                    entries.append(("file", name, item.mode, item.uid, item.gid, unpacked[_name(item.linkname)]))
                elif item.issym():
                    entries.append(("link", name, 0o777, item.uid, item.gid, item.linkname))
                elif item.ischr() or item.isblk():
                    entries.append(("dev", name, item.mode, item.uid, item.gid,
                                    ("c" if item.ischr() else "b", item.devmajor, item.devminor)))
                else:
                    raise BenchError("The package has an entry BEep can't install: " + item.name)
    return entries


def _populate(root, entries, everyone=False):
    """debugfs commands that create entries under root (root itself must exist). everyone: modes
    opened to 0777 like PM's chmod -R 777 /opt/jibo (Be runs as uid 2000)."""
    lines, made = [], {root}

    def parent(path):
        up = path.rsplit("/", 1)[0]
        if up not in made:
            parent(up)
            lines.extend(["mkdir " + _q(up)] + (["sif " + _q(up) + " mode 040777"] if everyone else []))
            made.add(up)

    for kind, name, mode, uid, gid, extra in entries:
        path, quoted = root + "/" + name, _q(root + "/" + name)
        mode = (mode | 0o777) if everyone else mode
        parent(path)
        if kind == "dir":
            if path not in made:
                lines.append("mkdir " + quoted)
                made.add(path)
            kind_bits = 0o040000
        elif kind == "file":
            lines.append("write " + images._debugfs_arg(extra) + " " + quoted)
            kind_bits = 0o100000
        elif kind == "link":
            lines += ["symlink " + quoted + " " + _q(extra), "sif " + quoted + " uid " + str(uid),
                      "sif " + quoted + " gid " + str(gid)]
            continue
        else:  # debugfs's mknod puts the whole name, slashes included, in the current folder
            folder, base = path.rsplit("/", 1)
            lines += ["cd " + _q(folder or "/"), "mknod {} {} {} {}".format(_q(base), *extra), "cd /"]
            kind_bits = 0o020000 if extra[0] == "c" else 0o060000
        lines += ["sif {} mode 0{:o}".format(quoted, kind_bits | mode & 0o7777),
                  "sif {} uid {}".format(quoted, uid), "sif {} gid {}".format(quoted, gid)]
    return lines


def build_image(package, image, work, size=SERVICES_SIZE, label="services", inode_ratio=8192):
    """A complete ext4 image of the partition from a BEaker package, the same size as the partition,
    in the stock images' format (1 KiB blocks, 128-byte inodes, the stock feature set). The system
    (label rootfs) uses the stock rootfs.ext4's and the robot's own mke2fs.conf inode ratio, 16384."""
    image = Path(image)
    entries = package_entries(package, Path(work) / "package")
    seed = str(uuid.uuid5(uuid.NAMESPACE_URL, "5x1:" + images.sha256_file(package)))
    image.unlink(missing_ok=True)
    with image.open("wb") as stream:
        stream.truncate(size)
    made = subprocess.run([_tool("mke2fs"), "-q", "-F", "-t", "ext4", "-O", FEATURES, "-b", "1024", "-I", "128",
                           "-i", str(inode_ratio), "-m", "5", "-L", label, "-U", seed,
                           "-E", "hash_seed={},root_owner=0:0".format(seed),
                           images._host_path(image), str(size // 1024)],
                          capture_output=True, text=True, timeout=600, env=_env())
    if made.returncode:
        raise BenchError("Couldn't make the new " + label + " filesystem: " + (made.stderr or made.stdout)[-300:])
    _debugfs(image, ["ssv default_mount_opts 0"] + _populate("", entries), work)  # stock: no default mount options
    shutil.rmtree(Path(work) / "package", ignore_errors=True)
    images._check_ext4(image)
    return image


# -- Writing changed blocks ----------------------------------------------------------------------

def _differing(device, units, local, log=None, digest=_sha):
    """The units whose hash on the device differs from digest(local(unit)). log: progress lines."""
    units, found, i, window = sorted(units), [], 0, getattr(device, "window", 4096)
    gap, progress = getattr(device, "gap", 64), _progress(log, "Checked", len(units) * BLOCK)
    while i < len(units):
        first, j = units[i], i
        # One span per request, split at gaps, so the device doesn't hash blocks nobody asked about
        # (a device whose requests cost more than reading a few blocks says a bigger gap).
        while j < len(units) and units[j] < first + window and (j == i or units[j] - units[j - 1] <= gap):
            j += 1
        remote = [_digest(h) for h in device.hashes(first * BLOCK, units[j - 1] - first + 1)]
        found += [u for u in units[i:j] if remote[u - first] != digest(local(u))]
        i = j
        progress(i * BLOCK)
    return found


def _image_units(image):
    stream = Path(image).open("rb")

    def local(unit):
        stream.seek(unit * BLOCK)
        return stream.read(BLOCK)
    return stream, local


def _write(device, local, units, log):
    done, progress = 0, _progress(log, "Wrote", len(units) * BLOCK)
    for first, count in ranges(units):
        step = getattr(device, "write_units", WRITE_UNITS)  # a fast-write device takes bigger requests
        for start in range(first, first + count, step):
            n = min(step, first + count - start)
            device.write(start * BLOCK, b"".join(local(u) for u in range(start, start + n)))
            done += n * BLOCK
            progress(done)


def install_image(device, image, log=print, label="services"):
    """Make every block the image's filesystem uses equal on the device: hashes first, write only the
    blocks that differ, then check every used block again. Blocks the new filesystem doesn't use
    are left as they are (nothing reads them)."""
    used = sorted(Ext4(FileSource(image).read, Path(image).stat().st_size).allocated())
    stream, local = _image_units(image)
    with stream:
        log("Comparing Jibo's {} with 5x1's ({} MiB in use)…".format(label, len(used) * BLOCK >> 20))
        differ = _differing(device, used, local, log)
        log("Writing {} MiB of changed blocks…".format(len(differ) * BLOCK >> 20))
        _write(device, local, differ, log)
        log("Checking every block of the new {}…".format(label))
        if _differing(device, used, local, log):
            raise BenchError("Jibo's {} didn't read back as written. Run Mod Jibo again to finish it.".format(label))
    return {"status": "verified" if differ else "unchanged", "blocks": len(differ)}


def replace_folders(device, size, packages, work, reference=None, log=print):
    """Make SKILLS_ROOT hold exactly the packages' folders: every folder already in it (stock, Phoenix's or any
    other skills) is deleted first; the rest of the partition (memories, photos, calibration) is kept.
    packages: {folder under SKILLS_ROOT: package path}. reference: this robot's own skills backup
    (an image path, or anything with read(offset, length) such as a .j5b partition), read instead of
    Jibo. Writes only changed blocks: new data first, metadata last."""
    work = Path(work)
    work.mkdir(parents=True, exist_ok=True)
    source = reference if hasattr(reference, "read") else FileSource(reference) if reference else device
    fs = Ext4(source.read, size, work / "skills-sparse.img")
    fs.healthy()  # also reads every group's bitmaps, which debugfs loads
    before = fs.allocated()
    lines, made = [], set()
    skills = fs.lookup(SKILLS_ROOT)
    if skills is None:
        raise BenchError("Jibo has no skills folder (/opt/jibo/Jibo/Skills), so BEep won't edit this partition.")
    for name, _ in sorted(fs.entries(fs.inode(skills))):
        lines += fs.removal(SKILLS_ROOT + "/" + name)
    for index, (folder, package) in enumerate(sorted(packages.items())):
        path = SKILLS_ROOT + "/" + folder
        log("Unpacking " + folder + "…")
        entries = package_entries(package, work / "packages" / str(index))
        parent = path.rsplit("/", 1)[0]  # @be for @be/be
        if parent != SKILLS_ROOT and parent not in made:
            lines += ["mkdir " + _q(parent), "sif " + _q(parent) + " mode 040777"]
        made.add(parent)
        lines += ["mkdir " + _q(path), "sif " + _q(path) + " mode 040777"] + _populate(path, entries, everyone=True)
    result = apply_edit(device, fs, before, lines, work, log)
    shutil.rmtree(work / "packages", ignore_errors=True)
    return result


def apply_edit(device, fs, before, lines, work, log=print, label="skills", again="Run Mod Jibo again"):
    """Run debugfs lines on fs's sparse copy (an Ext4 with an image; before = fs.allocated()), then write only
    the changed blocks to device: checked first, new data before metadata, superblock last, all read back."""
    work = Path(work)
    for _ in range(4):  # a block debugfs changed without BEep having read it first: read it, start over
        log("Putting the new {} into a copy of Jibo's filesystem…".format(label))
        _debugfs(fs.image, lines, work)
        changed = fs.changed()
        unread = [u for u in changed if u not in fs.units and u in before]
        if not unread:
            break
        fs.prefetch(unread)
        fs.reset()
    else:
        raise BenchError("BEep couldn't plan the {} change safely, so nothing was written.".format(label))
    images._check_ext4(fs.image)  # nothing goes to Jibo unless e2fsck finds the edited filesystem right
    known = sorted({u for u in changed if u in fs.units} | ({0} if changed else set()))
    log("Checking {} blocks on Jibo before writing…".format(len(known)))
    if _differing(device, known, fs.units.__getitem__, log):
        raise BenchError("Jibo's storage doesn't match what BEep read, so nothing was written. " + again + ".")
    stream, local = _image_units(fs.image)
    with stream:
        fresh = sorted(set(changed) - set(known))  # blocks that were free: harmless if a write stops here
        log("Writing {} MiB of new {}, then {} KiB of filesystem changes…".format(
            len(fresh) * BLOCK >> 20, label, len(known) * BLOCK >> 10))
        _write(device, local, _differing(device, fresh, local, log), log)  # hashed first: the mailbox writes only blocks it has seen
        if known:
            replace_blocks(device, known, fs.units.__getitem__, local, work, log, getattr(device, "partition", None))
        log("Checking every written block…")
        if _differing(device, changed, local, log):
            raise BenchError("The {} didn't read back as written. {} to finish.".format(label, again))
    if known:
        finished(work)
    fs.image.unlink()
    return {"status": "verified" if changed else "unchanged", "blocks": len(changed),
            "rollback": str(work / "rollback-blocks.bin")}


def undo(device, directory, log=print):
    """Put back the blocks a stopped change (replace_blocks) had written, from the originals saved in directory.
    Only when every block on Jibo is still either the original or the new one, which also proves that it's the same
    Jibo and that he hasn't started since. True when nothing of that change is left on him; False when this record
    doesn't fit what's on him, and then nothing is written."""
    directory = Path(directory)
    try:
        record = json.loads((directory / "rollback-blocks.json").read_text())
        units, saved = record["blocks"], (directory / record["image"]).read_bytes()
        if len(saved) != len(units) * BLOCK or record.get("sha256", hashlib.sha256(saved).hexdigest()) != \
                hashlib.sha256(saved).hexdigest():
            return False
        digests = record.get("new")
        if not digests:  # BEep up to 2.3.3 kept no hashes, but its edited image stays beside a stopped change
            image = next(p for p in (directory / n for n in ("skills-sparse.img", "sparse.img", "edited-var.img", "backup-var.img"))
                         if p.is_file())
            stream, local = _image_units(image)
            with stream:
                digests = [_sha(local(u)).hex() for u in units]
        old = {u: saved[i * BLOCK:(i + 1) * BLOCK] for i, u in enumerate(units)}
        del saved
        new = {u: bytes.fromhex(h) for u, h in zip(units, digests, strict=True)}
        if 0 not in old:  # up to 2.3.3, a var change that left the superblock alone
            old[0] = device.read(0, BLOCK)
            new[0] = _sha(old[0])
    except (OSError, ValueError, KeyError, TypeError, StopIteration):
        return False
    first = _digest(device.hashes(0, 1)[0])
    if first not in (_sha(old[0]), new[0], _sha(unclean(old[0]))):
        return False
    changed = _differing(device, old, old.__getitem__, log)
    other = [u for u in _differing(device, changed, new.__getitem__, log, digest=bytes) if u]
    if other:
        return False
    if not changed or (first == new[0] and len(changed) == sum(_sha(old[u]) != new[u] for u in old)):
        return True  # it never started, or it finished
    log("The last change to Jibo's storage stopped partway. Putting back the {} KiB it had changed…".format(
        len(changed) * BLOCK >> 10))
    write_marked(device, changed, old[0], old.__getitem__, log)
    if _differing(device, old, old.__getitem__, log):
        raise BenchError("The original blocks didn't read back as written.")
    return True


# -- Reading Jibo: his system slots --------------------------------------------------------------

def write_order(sources):
    """Root slots in the order to write them: the slot Jibo probably doesn't boot first, so the one he
    boots stays as it was until the new system is written and checked in the other.
    U-Boot boots activeroot (its environment is in eMMC boot1, which the USB loader can't reach). Each
    boot mounts only that slot read-write, raising its ext4 mount count, and Jibo's updater ends an os
    update by copying the booted slot over the other (equal counts), so the higher count is the slot he
    booted last. Equal or unreadable: rootfsA, U-Boot's default. sources: {slot: read(offset, length) or None}."""
    def mounts(slot):
        try:
            sb = sources.get(slot) and sources[slot].read(1024, 1024)
        except Exception:  # an unreadable slot is written first; it can't be the one that boots
            return -1
        return struct.unpack_from("<H", sb, 0x34)[0] if sb and struct.unpack_from("<H", sb, 0x38)[0] == 0xEF53 else -1
    booted = "rootfsB" if mounts("rootfsB") > mounts("rootfsA") else "rootfsA"
    return [slot for slot in SLOTS if slot != booted] + [booted]


# -- var: mode, Wi-Fi, and BEaker for updates ----------------------------------------------------

def edit_var(source, destination, ssid, password=None, open_network=False, endpoint=OTA_ENDPOINT):
    """One var copy with: mode oobe (every robot, so 5x1's setup skill runs on his first boot); the Wi-Fi
    network (none given: saved networks stay as they are and his setup screens ask); credentials.json pointed at BEaker (keys kept, local keys when missing, like PM step 6);
    no queued update; and no Phoenix server names in /etc/hosts. Everything else on var stays as it was."""
    destination = Path(destination)
    previous = images.inspect_var(source)["mode"]
    mode = "oobe"
    middle = destination.with_name(destination.name + ".mode-wifi")
    middle.unlink(missing_ok=True)
    edit = images.edit_mode_wifi(source, middle, mode, ssid, password, open_network) if ssid else \
        images.edit_mode(source, middle, mode)
    try:
        _, destination, _ = images._copy_for_edit(middle, destination)
    finally:
        middle.unlink(missing_ok=True)
    try:
        temp = destination.with_name(destination.name + ".work")
        temp.mkdir(exist_ok=True)
        if not ssid:  # the stock Wi-Fi startup fixes a network edit also makes
            radio, hook, _ = images._adjust_stock_wifi_startup(destination, temp, compact=True)
            edit.update(rtm2_wifi_startup_adjusted=radio, wifi_server_check_hook_added=hook)
        raw = images._extract(destination, CREDENTIALS, temp / "credentials", optional=True)
        content, new_keys = credentials(raw, endpoint)
        if raw is None:
            images._put_factory_file(destination, CREDENTIALS, content, temp, 0o600)
        else:
            images._replace_file(destination, CREDENTIALS, content, temp)
        images._run_debugfs(destination, "rm " + OTA_QUEUE, writable=True, allow_missing=True)
        hosts = images._extract(destination, HOSTS, temp / "hosts", optional=True)
        clean_hosts = hosts and PHOENIX_SUPERSEDED.sub(b"", PHOENIX_BLOCK.sub(b"", hosts))
        if hosts != clean_hosts:
            images._replace_file(destination, HOSTS, clean_hosts, temp)
        images._replay_journal_on_copy(destination)
        if images._extract(destination, CREDENTIALS, temp / "check") != content or \
                images._extract(destination, OTA_QUEUE, temp / "queue", optional=True) is not None:
            raise images.ImageError("The update settings did not survive image readback.")
        shutil.rmtree(temp, ignore_errors=True)
    except Exception:
        destination.unlink(missing_ok=True)
        raise
    return {"previous_mode": previous, "mode": mode, "oobe": mode == "oobe", "new_keys": new_keys,
            "phoenix_hosts_removed": hosts != clean_hosts,
            "wifi_startup_fixed": bool(edit["rtm2_wifi_startup_adjusted"] or edit["wifi_server_check_hook_added"])}


def credentials(raw, endpoint=OTA_ENDPOINT):
    """PM's step 6: keep his keys, make local ones when there are none, region api, BEaker's endpoint."""
    try:
        data = json.loads(raw.decode("utf-8")) if raw and raw.strip() else {}
    except (UnicodeDecodeError, ValueError):
        data = {}  # unreadable: as good as none
    if not isinstance(data, dict):
        data = {}
    new_keys = not (data.get("accessKeyId") and data.get("secretAccessKey"))
    if new_keys:
        data.update(accessKeyId="local-" + uuid.uuid4().hex, secretAccessKey=uuid.uuid4().hex + uuid.uuid4().hex)
    data.update(region="api", endpoint=endpoint)
    return (json.dumps(data) + "\n").encode("utf-8"), new_keys
