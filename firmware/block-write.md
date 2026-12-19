# Changed-block var writes: the loader's block mailbox

`jibo_blocks.write_changed_blocks` writes only the 4 KiB blocks an edit changed
(about 22 blocks, 88 KiB, for int-developer plus the boot-screen status) after
checking the live blocks, the ext4 superblock and the touched groups'
descriptors and bitmaps against the reference image, and checks every written
block afterwards. It needs a device with `read(offset, length)` and
`write(offset, data)` at arbitrary block offsets inside var.

## Why the pinned loader can't be that device

- `var` is a U-Boot `part` alternative. DFU 1.1 has no seek: U-Boot's
  `dfu_write`/`dfu_read` start at offset 0 on the first block and advance
  `dfu->offset` with each block, so any write starts at the beginning of var.
  A short (prefix) write is possible but only helps when every changed block
  is near the start; Wi-Fi's file sits in group 66 of 69.
- The `emmc-NNN` raw alternatives are upload-only (refused in
  `firmware/entry.patch`), and only `skills-NNN` slices are writable.
- A partial read of `var` leaves the alternative's read state (`inited`,
  offset, block sequence) until a short block or the `dfu` command restarts.
  A following download to the same alternative would then continue from that
  offset, so never mix a partial read with a write in one DFU session.
- The file RPC (`firmware/file-level.patch`) only replaces existing
  single-block files of up to 4 KiB. It covers mode.json and the Wi-Fi file
  (BEep's Wi-Fi step uses it), but not the boot-screen status, which adds files.

So with the pinned loader the fast path keeps one whole-var write with a
whole-var readback, and changed-block writes run in slow mode (`ShofelEmmc`,
ShofEL's emmc_server payload, raw sectors while Jibo is in RCM).

## The block mailbox (`firmware/block-rpc.patch`, candidate only)

`scripts/build_loader.py ... --dfu-queue-candidate --block-rpc-candidate`
applies it on top of the file-RPC and queued-transfer patches. It reuses the
file RPC's mailbox plumbing (request buffering, state reset on a fresh request
or an aborted upload, partition binding with the GPT bounds and overlap
checks, response upload) and adds `drivers/dfu/jibo_block_rpc.c`.

- Alternatives: the read-only marker `jibo-block-v1`, and one pair for each
  partition the file RPC serves (var, services, skills, rootfsA, rootfsB, when
  in the GPT): `jibo-block-<partition>-in` (download a request) and
  `jibo-block-<partition>-out` (upload its response). The partition is the
  alternative, not a request field, so a request can't name another one; the
  raw `emmc-NNN` alternatives get no mailbox.
- Request (little-endian, 29-byte header): magic `JIBOBK1\0`, op (u8), 16-byte
  nonce, count (u32), then
  - op 1 read: `count` × u32 block, 1–240 blocks;
  - op 2 compare-and-write: `count` × (u32 block, the SHA-256 the block has
    now, its 4096 new bytes), 1–240 blocks, no block twice;
  - op 3 hash range: u32 first block, `count` 1–2048.
  Blocks are 4 KiB units from the partition start and must lie wholly inside
  it (a trailing partial block is unreachable). 240 blocks keep a request under
  the 1 MiB DFU buffer; 2048 hashes read 8 MiB per request, a guess at what
  fits the host's DFU status timeout that a robot has to confirm.
- Response (61-byte header, like the file RPC's): magic `JIBOBR1\0`, the
  request nonce, status (u8), body length (u32), SHA-256 of the body, body.
  Read bodies are the blocks, write bodies the SHA-256 of each block read back
  after writing, hash bodies one SHA-256 per block. Status 1 bad request,
  2 block outside the partition, 5 a current block's SHA-256 differs, 7 eMMC
  I/O error, 8 an earlier write failed (writes refused until the loader is
  reloaded; reads still work). A non-zero status has an empty body. A request
  without the magic or under 29 bytes gets no response (a DFU error).
- A write checks every index and every current block's SHA-256 before its
  first `blk_dwrite`; any failure means nothing was written. Then each block
  is copied to a DMA-aligned buffer, written at `part.start + block * 8`, read
  back and hashed. A write or read-back I/O error poisons further writes.

Host side, `jibo_block_rpc.BlockRpc(transport, partition)` is the device:
`read`, `hashes(offset, count)`, and `write`, which only writes blocks it has
read or hashed, sends those hashes as the precondition and checks the
read-back hashes. `write_changed_blocks` compares by hash when the device has
`hashes`, and `jibo_blocks.write_var_edit` uses the mailbox when
`jibo_block_rpc.available(listing)` sees `jibo-block-v1`, else the whole-var
write. `tests/test_block_rpc.py` compiles `jibo_block_rpc.c` out of this patch
for the host and checks that it answers every test vector byte for byte like
the Python fake loader.

## What only a robot can prove

The candidate (`assets/block-rpc-candidate/`) was built with GCC 15, not the
pinned GCC 4.9.3 (`docs/loader-build.md`), and has never run. `assets/loader.bin`
and its pins are unchanged. Before any release it needs: ShofEL entry and DFU
enumeration with the new alternatives; reads and hash ranges matching a
backup; a stale write refused with the partition unchanged; a write with
matching readback; how long 240-block writes and 2048-block hash ranges take
against the host's timeouts; and a normal boot afterwards.
