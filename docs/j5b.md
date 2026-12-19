# Jibo 5x1 Backup (.j5b)

One file holding a Jibo's partitions byte for byte, except that runs of empty (all-zero) 4 KiB blocks are
stored as a count instead of the zeros. Expanding a partition gives exactly the bytes that were read from
Jibo; its SHA-256 is saved and checked. BEep writes these for Back up eMMC and Mod Jibo's backup;
`jibo_j5b.py` reads and writes them, and the toolkit's Restore, Check files and Delete accept them next to
the older backup sets (`backup-set.json` folders), which keep working unchanged.

All integers are little-endian. Partition offsets are bytes from the start of the partition.

## Layout

```
header     magic "JIBO5X1B" (8 bytes)
           u16 major version (1), u16 minor version (1; 0 before file sets)
           u32 block size (4096)
           u32 metadata length M
           M bytes metadata (UTF-8 JSON)
           u32 CRC-32 (zlib) of every header byte before it
data       each partition's records, one partition after another, then the bytes of saved files
index      UTF-8 JSON
trailer    u64 index file offset, u64 index length, 32 bytes SHA-256 of the index, "J5BINDEX" (8 bytes)
```

A reader checks the header CRC, then reads the last 56 bytes (the trailer), checks its magic, that the index
ends where the trailer starts, and the index SHA-256. A file without a valid trailer didn't finish saving.
A different major version is refused ("saved by a newer BEep"); minor versions only add fields.

While a backup is being written the file is named `<name>.j5b.part`; it gets its final name only after the
index and trailer are written and flushed.

## Records

```
DATA   "D" (1 byte), u32 length (1 .. 1 MiB), then that many bytes
ZERO   "Z" (1 byte), u32 count of empty 4 KiB blocks (>= 1)
```

Blocks are aligned to the start of the partition. A block whose 4096 bytes are all zero becomes part of a
ZERO record; consecutive empty blocks share one record (a new one every 2^32 - 1 blocks). Everything else is
DATA, merged up to 1 MiB per record. A partition size that isn't a whole number of blocks ends with its last
partial block as DATA (even when it is zero). The records of a partition cover exactly its size.

The writer looks for empty blocks wherever they are (the end of a partition is the common case); it costs one
compare per 1 MiB when the data is all zero, and one per block otherwise.

## Metadata (header JSON)

Known when the backup starts:

- `kind`: `"jibo-5x1-backup"`
- `created_utc`: ISO time the backup started
- `device_tag`: the robot's USB identity (`serial-sha256:<eMMC CID hash>`), the same value backup sets use
- `beep_version`: the BEep that made it
- `layout`: every partition Jibo's USB loader exposed: `{name, size_bytes, first_lba, last_lba}`
- `scope`: `"full"` (whole partitions) or `"personal"` (var whole, plus file sets)
- `planned`: the partitions this backup set out to save, in order (system first, then `skills` unless the
  owner left out his memories, photos and skills; only `var` for a personal backup)

## Index (footer JSON)

Known when the backup ends:

- `partitions`: the partitions actually saved, in file order, each
  `{name, size, start, end, sha256, map}`: `start`/`end` are the file offsets of its first record and just
  past its last; `sha256` is of the expanded partition; `map` is a sparse list of `[partition offset,
  file offset]` pairs, one at the first record that starts at least 1 MiB past the previous pair.
- `status`: `"complete"`, or `"stopped"` when the owner stopped during a partition (that partition is left out
  entirely; the ones before it are whole and usable)
- `robot_name`: Jibo's name when var was read and has one
- `files` (1.1, personal backups only): file sets, each `{partition, roots, entries}`. `roots` are the paths
  that were asked for inside that partition's filesystem (`/jibo/Knowledge` on the skills partition is
  `/opt/jibo/Knowledge` on Jibo); a root Jibo didn't have has no entries. `entries` lists every folder,
  file and symbolic link under the roots that were found, parents before children:
  `{path, type ("dir", "file" or "link"), mode (permission bits), uid, gid, mtime (seconds), size}`, plus
  `target` for a link, and `at` (file offset of its bytes, stored as they are, uncompressed) and `sha256`
  for a file. Device nodes, sockets and pipes are left out. Hard links are saved once per name.

## Personal backups

A personal backup holds var whole (his identity and keys, mode, Wi-Fi, settings and the calibration on
var) and file sets copied out of the other partitions file by file (`jibo_files.py`): on `skills`,
`/jibo/Knowledge` (memories), `/jibo/Photos`, `/jibo/Recordings` and `/mfg` (factory calibration); on the
first root slot that has it, every calibration file the toolkit's `jibo_calibration.ITEMS` lists outside var
(`/etc/pointercal`). Only the filesystem metadata and those files' own blocks are read from Jibo. Restoring
deletes each saved root on Jibo and recreates it exactly as saved, writing only changed blocks; nothing
outside the roots changes. The toolkit's Restore refuses personal backups (BEep restores them).

A 1.0 reader opens a 1.1 file and ignores `files`, so it sees a personal backup as var only.

## Random access

To read `length` bytes at `offset` of a partition: find the last map pair at or before `offset` (or the
partition's `start`), seek there and walk record headers forward, skipping DATA bodies that end before
`offset`. DATA records are at most 1 MiB and map pairs are about 1 MiB apart, so a read touches a few MiB
at most, however big the partition is.

Random reads don't check the SHA-256 (they read part of a partition); `expand` and `verify` do. A saved
file is read with `file_chunks(entry)`, which checks its SHA-256 at the end; `verify_files(partition)`
checks every file of a set.

## Errors

Readers raise `jibo_j5b.J5bError` with a sentence an owner can act on: not a .j5b file; saved by a newer BEep;
didn't finish saving; header or index doesn't match its checksum; a partition doesn't match its SHA-256,
is cut short or damaged inside. A failed expansion removes the file it was writing.
