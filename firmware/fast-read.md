# Fast read: bulk USB backups from the RAM loader (read-only)

`firmware/fast-read.patch` (applied after `block-rpc.patch`, `scripts/build_loader.py
--fast-read-candidate`) adds a second USB interface beside DFU in the loader's one configuration. DFU
stays interface 0 and works as before; writes keep using DFU and the block mailbox. Host side:
`jibo_fast_read.py`.

## Why

DFU reads ride ep0 control transfers (64-byte packets) and the loader fills its 1 MiB buffer from eMMC
while USB idles: about 10 MB/s. Bulk endpoints move 512-byte packets, and the loader reads the next
chunk from eMMC while the previous one is on the wire. eMMC is unchanged (8-bit SDR, 48 MHz).

## Interface

- Class 0xFF (vendor), subclass 0x4A, protocol 0x46, string `jibo-fast-read-v1`, one bulk IN and one
  bulk OUT endpoint. Never class 0x08: no OS may see a disk it could offer to format.
- The DFU listing also gains a read-only marker alternative `jibo-fast-read-v1` (uploads and downloads
  refused, like `jibo-block-v1`), so `dfu-util -l` text is enough to detect it.

## Wire format (little-endian)

Request, 64 bytes on bulk OUT:

| offset | field |
| --- | --- |
| 0 | `JIBOFR1\0` |
| 8 | tag (u32, echoed in every chunk) |
| 12 | 0 (u32) |
| 16 | partition name, NUL-terminated in 16 bytes: `var`, `services`, `skills`, `rootfsA`, `rootfsB`, `recovery` |
| 32 | start sector (u64, 512-byte sectors from the partition start) |
| 40 | sector count (u64, > 0) |
| 48 | 16 zero bytes |

The partition is found by GPT name with the file/block mailboxes' checks (unique name, 512-byte
sectors, inside the usable area, no overlap) and the range must lie inside it. Raw `emmc-NNN` areas
and other partitions are never served.

Every chunk is one bulk IN transfer: a 64-byte header, plus the data for DATA chunks. Header + data
is never a multiple of 512, so every chunk ends in a short packet and lands in its own host transfer.

| offset | field |
| --- | --- |
| 0 | `JFR1` |
| 4 | kind: 1 DATA, 2 ZERO, 3 END, 4 ERROR |
| 5 | status (ERROR only): 1 malformed request, 2 range outside the partition, 6 partition missing or failing the checks, 7 eMMC read error |
| 8 | tag |
| 12 | length in bytes (DATA/ZERO; at most 128 KiB, whole sectors) |
| 16 | byte offset from the partition start |
| 24 | SHA-256 (END only) of the whole range as read from eMMC, zero chunks included |
| 56 | 8 zero bytes |

A chunk the loader found all zero is sent as ZERO, header only. The stream ends with END or ERROR. A
new request replaces the stream; at most two chunks already queued still go out with the old tag,
and the host skips them.

## Host

`available(listing_or_descriptor)` and `read_partition(port, name, start_block, count, sink,
progress=None)` (blocks are 512-byte sectors; `sink(kind, offset, data_or_length)` gets `'data'`
bytes or a `'zero'` length, in order; the return value is the SHA-256 hex). Four bulk IN transfers
stay queued through `jibo_dfu_libusb.LibusbDevice` (UsbDk on Windows). Any mismatch, gap, short or
failed transfer raises `FastReadError`; `FastReadUnavailable` (a subclass) is raised only before
anything reached the sink, so callers can fall back to the DFU read.

## Tests

`tests/test_fast_read.py` compiles `jibo_fast_read.c` out of the patch for the host
(`tests/fakes/block_rpc_c/fast_read_harness.c`) and checks it against an independent Python model,
chunk for chunk, then runs the host module over a fake libusb with the model or the C code as the
device, including corrupted, short, stalled and leftover chunks.

## What only a robot can prove

Never run on hardware. Needed: the composite device enumerates on Linux, Windows (UsbDk) and macOS
with DFU unchanged (dfu-util, the toolkit's pipeline, detach/reset); the vendor interface can be
claimed on each OS; a full partition read matches a DFU backup byte for byte and by SHA-256; and the
real throughput. Expected speed is an estimate: eMMC (~35-45 MB/s), the loader's software SHA-256 and
zero check on the same CPU, and USB 2.0 bulk (~35-40 MB/s) suggest 20-30 MB/s, but the SHA-256 cost
with the L2 cache off has not been measured.
