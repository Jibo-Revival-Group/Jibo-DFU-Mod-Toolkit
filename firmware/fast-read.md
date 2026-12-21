# Fast read and write: bulk USB transfers from the RAM loader

`firmware/fast-read.patch` (applied after `block-rpc.patch`, `scripts/build_loader.py
--fast-read-candidate`) adds a second USB interface beside DFU in the loader's one configuration. DFU
stays interface 0 and works as before. Host side: `jibo_fast_read.py`.

## Why

DFU rides ep0 control transfers (64-byte packets) and the loader fills its 1 MiB buffer from eMMC
while USB idles: 6.4 MiB/s measured on a CPU-attached port. Bulk endpoints move 512-byte packets, and
the loader moves the next chunk between eMMC and RAM while the previous one is on the wire. eMMC is
unchanged (8-bit SDR, 48 MHz).

## Where the time went (first robot runs: 12 MiB/s per 128 KiB chunk = 10.8 ms)

- U-Boot's `tegra_mmc.c` waited 1 ms after every eMMC command, and a read is three (CMD16 block
  length, CMD18, CMD12): 3 ms per chunk. The patch drops that pause (only when the fast read is
  configured); every phase it covered is already polled, as in Linux's sdhci-tegra.
- SHA-256 in C at 700 MHz (about 35 instructions per byte, measured by emulation of U-Boot's
  `lib/sha256.c` built the same way; -O2 doesn't help) cost ~4-5 ms per chunk on top of the eMMC
  transfer. It now runs in 1 KiB steps from the eMMC driver's DMA wait loop (`jibo_mmc_wait_hook`):
  reads hash the previous chunk while the next one streams in; writes hash the chunk being written.
- eMMC data at 48 MHz x 8 bit is ~2.7 ms per chunk; USB 2.0 bulk ~3.3 ms, overlapped.
- Uncached stack (first robot run of the above, 3 MiB/s with ~36 ms per chunk spent hashing): U-Boot
  2016.05 maps 1 MiB under malloc uncached (`CONFIG_SYS_NONCACHED_MEMORY`, used by tegra-sound) but
  never reserves it, so gd/FDT/stack sit right below malloc and, for some image sizes, inside it.
  The 384 KiB of write buffers moved malloc to 12 KiB above a 1 MiB boundary and put the whole
  stack in uncached memory. The patch backports upstream's `reserve_noncached` in `board_f.c`.

- Per request (~175 ms before the first chunk, measured on Windows and Linux alike, whatever the size):
  the range check looked the partition up with `part_get_info` for all 128 GPT slots, twice (name, then
  overlap), and U-Boot's `part_get_info_efi` reads and CRC-checks the whole GPT (header + 16 KiB of
  entries) on every call: ~255 GPT reads per request. Since cand5 a partition that passed is
  remembered for the loader's run (the GPT's sectors are read-only in this loader and the DFU list is
  built from it once), so only the first request per partition pays. The harness counts the lookups
  (`test_the_gpt_is_checked_once_per_partition_not_per_request`: 255 then 0, was 255 every request).

## Interface

- Class 0xFF (vendor), subclass 0x4A, protocol 0x46, string `jibo-fast-read-v1`, one bulk IN and one
  bulk OUT endpoint. Never class 0x08: no OS may see a disk it could offer to format.
- The DFU listing also gains a marker alternative `jibo-fast-read-v1` (uploads and downloads refused,
  like `jibo-block-v1`), so `dfu-util -l` text is enough to detect it.

## Wire format (little-endian)

Request, 64 bytes on bulk OUT:

| offset | field |
| --- | --- |
| 0 | `JIBOFR1\0` (read) or `JIBOFW1\0` (write) |
| 8 | tag (u32, echoed in every chunk) |
| 12 | 0 (u32) |
| 16 | partition name, NUL-terminated in 16 bytes: `var`, `services`, `skills`, `rootfsA`, `rootfsB`; reads also `recovery` |
| 32 | start sector (u64, 512-byte sectors from the partition start) |
| 40 | sector count (u64, > 0) |
| 48 | 16 zero bytes |

The partition is found by GPT name with the file/block mailboxes' checks (unique name, 512-byte
sectors, inside the usable area, no overlap) and the range must lie inside it. Raw `emmc-NNN` areas
and other partitions are never served. A loader without writes answers a write request with ERROR 1.

Every chunk the loader sends is one bulk IN transfer: a 64-byte header, plus the data for DATA chunks.
Header + data is never a multiple of 512, so every chunk ends in a short packet and lands in its own
host transfer.

| offset | field |
| --- | --- |
| 0 | `JFR1` |
| 4 | kind: 1 DATA, 2 ZERO, 3 END, 4 ERROR, 5 READY (write accepted) |
| 5 | status (ERROR only): 1 malformed request, 2 range outside the partition, 6 partition missing or failing the checks, 7 eMMC read/write error, 8 an earlier fast write failed (reload the loader), 9 a write chunk was malformed or out of order |
| 8 | tag |
| 12 | length in bytes (DATA/ZERO; at most 128 KiB, whole sectors) |
| 16 | byte offset from the partition start (where the stream is) |
| 24 | SHA-256 (END only) of the whole range as read from (or written to) eMMC, zero chunks included |
| 56 | diagnostics: u32 microseconds inside eMMC transfers so far, u32 microseconds hashing outside them |

Read: a chunk the loader found all zero is sent as ZERO, header only. The stream ends with END or
ERROR. A new request replaces a read stream; at most two chunks already queued still go out with the
old tag, and the host skips them.

Write: the loader answers READY (or ERROR, having written nothing). The host then sends the range as
chunks on bulk OUT, in order, each exactly 64 + 128 KiB bytes: a header (`JFW1`, kind 1, tag,
length, byte offset, the rest zero, same layout as above) and the data, zero-padded after the last
sector. The loader checks every header against its position before writing, writes `length` bytes
with one multi-block write, and sends END (SHA-256 of everything written) or ERROR when done. Fixed-size
transfers keep a short packet from ever landing mid-request in the loader's chained OUT buffers. Any
write failure ends the stream; reload the loader before the next fast write (an eMMC write error also
refuses later fast writes, status 8, like the block mailbox). The SHA-256 only proves what the loader
received: callers still read the range back.

## Host

`available(listing_or_descriptor)`, `read_partition(port, name, start_block, count, sink,
progress=None)` (blocks are 512-byte sectors; `sink(kind, offset, data_or_length)` gets `'data'`
bytes or a `'zero'` length, in order; the return value is the SHA-256 hex) and
`write_partition(port, name, start_block, count, source, progress=None)` (reads `source.read()` in
order). Four bulk transfers stay queued through `jibo_dfu_libusb.LibusbDevice` (UsbDk on Windows). Any
mismatch, gap, short or failed transfer raises `FastReadError`; `FastReadUnavailable` (a subclass) is
raised only before anything reached the sink or eMMC, so callers can fall back to DFU.

## Tests

`tests/test_fast_read.py` compiles `jibo_fast_read.c` out of the patch for the host
(`tests/fakes/block_rpc_c/fast_read_harness.c`, whose fake eMMC calls the DMA-wait hook) and checks
it against an independent Python model, chunk for chunk and disk for disk, then runs the host module
over a fake libusb with the model or the C code as the device, including corrupted, short, stalled
and leftover chunks, refused writes and a failing eMMC.
