# Changed-block var writes: what the RAM loader would need

`jibo_blocks.write_changed_blocks` writes only the 4 KiB blocks an edit changed
(about 22 blocks, 88 KiB, for int-developer plus the boot-screen status) after
checking the live blocks, the ext4 superblock and the touched groups'
descriptors and bitmaps against the reference image, and reads every written
block back. It needs a device with `read(offset, length)` and
`write(offset, data)` at arbitrary block offsets inside var.

## Why the current loader can't be that device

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

So the fast path keeps one whole-var write with a whole-var readback, and
changed-block writes run in slow mode (`ShofelEmmc`, ShofEL's emmc_server
payload, raw sectors while Jibo is in RCM).

## The loader change

A block mailbox next to the file RPC, built the same way:

- Alternatives `jibo-block-var-in` (download) and `jibo-block-var-out`
  (upload), plus a read-only marker alternative `jibo-block-v1` so the host
  only uses it when present.
- Request: magic `JIBOBK1\0`, op (1 read, 2 compare-and-write), 16-byte
  nonce, count N (at most 240, so one request fits the 1 MiB DFU buffer),
  then N entries of `u32 block` (4 KiB units inside var), and for writes the
  SHA-256 the block must have now and its 4096 new bytes.
- Write: reject the whole request before touching eMMC if any index is
  outside var or any current block's SHA-256 differs (status 5, nothing
  written); else write each block with `blk_dwrite` at `var.start + block*8`,
  read each back, and answer status 0 with the read-back SHA-256 per block.
  Reads answer the blocks' bytes (at most 240 blocks per response).
- Reset the mailbox state on a fresh request, like the file RPC does.

Host side, a small `BlockRpc` device with `read`/`write` over those two
alternatives plugs into `write_changed_blocks` unchanged; BEep would use it
when the loader lists `jibo-block-v1` and keep the whole-var write otherwise.

Building it: patch the loader source (`vendor/jibo-ram-dfu-v1-source.tar.gz`,
`firmware/*.patch`), rebuild with the pinned Buildroot 2015.11 toolchain
(`docs/loader-build.md`), refresh `assets/manifest.json` and the ShofEL entry
payloads for the new loader hash (`scripts/build_file_level_entry.py`). BEep's
`build/shofel.py` pins the host to whatever `assets/loader.bin` hashes to. It
needs a hardware test (reads, rejected stale writes, writes, readback, then a
normal boot) before any release; none of this has been built or run yet.
