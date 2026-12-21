# Reproducing the RAM DFU loader

The included file-level loader is built from the source snapshot in `vendor/jibo-ram-dfu-v1-source.tar.gz` plus this repository's `firmware/entry.patch`, `firmware/cid-serial.patch`, `firmware/file-level.patch`, `firmware/dfu-queue.patch`, and `firmware/jibo_dfu_entry.h`. The validated build uses the Buildroot 2015.11 ARM host toolchain, GCC 4.9.3.

The matching host toolchain used for validation was at `/home/super/jibo-audit/ram-uboot-build/output/host`. That path belongs to a separate local build tree and is not included in this repository or the source archive. Provide your own matching `output/host` directory when reproducing the loader.

From the toolkit repository root:

```sh
mkdir -p /tmp/jibo-loader-source /tmp/jibo-loader-build
tar -xzf vendor/jibo-ram-dfu-v1-source.tar.gz -C /tmp/jibo-loader-source
python3 scripts/build_loader.py \
  --source /tmp/jibo-loader-source/jibo-ram-dfu-v1-source/u-boot \
  --host /home/super/jibo-audit/ram-uboot-build/output/host \
  --out /tmp/jibo-loader-build/ram-dfu-loader \
  --file-level-candidate --dfu-queue-candidate
```

The included padded image is 432,064 bytes with SHA-256
`7105edf6d7d9b68e32aef3f2c331a348e0612210cc9bd1c06bb26bba33b8e8c0`. Its checked
manifest is `assets/manifest.json`. This build accepts one-block extents and
legacy one-block direct-pointer files. Dirty filesystems remain unsupported for
fast file access; let Linux recover them before retrying, or choose the full-var path.

`--dfu-queue-candidate` applies `firmware/dfu-queue.patch` for faster partition transfers:

- Each SETUP clears stale ep0 completion bits in `ci_udc`. Without this, a host that queues
  requests could have a DFU_DNLOAD completed, and written, before its data arrived.
- The ep0 buffer and advertised DFU transfer size grow from 4 KiB to 32 KiB. DFU_UPLOAD
  returns the requested `wLength`, so dfu-util 0.9, which limits itself to 4 KiB on Linux,
  keeps working. Requests longer than the buffer are refused.
- The read-only `jibo-dfu-queue-v1` alternate tells the host that queued writes are safe.

Without `--dfu-queue-candidate` the script still reproduces the previous 432,000-byte image,
SHA-256 `fd5fc5b1759ddbdbb0da88ac89c425ab95eb0bc494917cfe27daf71e55a31095`.

Verify the padded output with:

```sh
python3 - <<'PY'
from pathlib import Path
import hashlib

raw = Path('/tmp/jibo-loader-build/ram-dfu-loader/u-boot-dtb-tegra.bin').read_bytes()
padded = raw + bytes((-len(raw)) % 16)
assert len(padded) == 432064
assert hashlib.sha256(padded).hexdigest() == '7105edf6d7d9b68e32aef3f2c331a348e0612210cc9bd1c06bb26bba33b8e8c0'
print('Queued-transfer loader reproduced')
PY
```

## Block-mailbox candidate (GCC 15, never run on a robot)

`--block-rpc-candidate` (needs `--dfu-queue-candidate`) applies `firmware/block-rpc.patch`, the
changed-block mailbox described in [block-write.md](../firmware/block-write.md). The Buildroot 2015.11
toolchain wasn't available, so this candidate was built with Ubuntu's `arm-linux-gnueabihf-gcc` 15.2
and dtc 1.7.2 through a fake `--host` directory:

- `usr/bin/arm-buildroot-linux-gnueabihf-*` link to the `arm-linux-gnueabihf-*` tools, except `gcc`,
  a wrapper adding `-mfloat-abi=soft` (U-Boot's `cc-option -march=armv7-a` probe otherwise fails
  against the hard-float default and falls back to the invalid `-march=armv5`);
- `usr/bin/cc` and `usr/bin/gcc` wrap the host `gcc` with `-fcommon` and swap `lib/rsa/rsa-sign.c`
  (mkimage signing, which doesn't build against OpenSSL 3 and isn't in the loader) for a stub;
- `KCFLAGS="-std=gnu89 -fcommon"` in the environment.

The same method rebuilding the unmodified queued-transfer loader gives 415,264 bytes padded
(SHA-256 `36e9dc7fcbf2286e39869026c9841d8003d3c6e25c75faf4e31801716aabf10f`), not the pinned
432,064-byte image: GCC 15 drops about 16 KiB of code GCC 4.9.3 kept (unreachable functions such as
`cli_secure_boot_cmd`), and dtc 1.7.2 no longer emits the legacy `linux,phandle` properties (the
device trees are otherwise identical). So the method compiles this tree, but its output is different
code that has to be proven on a robot.

`--fast-read-candidate` (needs `--block-rpc-candidate`) also applies `firmware/fast-read.patch`, the
read-only bulk stream for backups described in [fast-read.md](../firmware/fast-read.md).

The candidate in `assets/block-rpc-candidate/` now carries both: built with
`--file-level-candidate --dfu-queue-candidate --block-rpc-candidate --fast-read-candidate`, it is
424,320 bytes padded (raw 424,305), SHA-256
`252b0d6ca6550e3478ebc94d0747ce78e2f5edc19a2ad97160ac3317a3e846d4` (the block-mailbox-only build was
419,584 bytes, `fba53088…`). Its manifest and ShofEL entry payloads match it
(`scripts/build_file_level_entry.py --loader assets/block-rpc-candidate/loader.bin --build-payloads`,
arm-none-eabi-gcc 14: `intermezzo.bin` matches the pinned one, `dfu_stage2.bin` is 10,008 bytes,
SHA-256 `c1dda8eb96532e0adbadf7ba8455539eaf354212ab3d4cbe13c15385a2d58270`; the same compiler gives a
10,008-byte stage for the pinned loader too, against the pinned 9,992). `assets/loader.bin`,
`assets/manifest.json`, `assets/entry-payloads` and `scripts/package.py`'s pin are unchanged. Promote
the candidate (copy it over those and update the pins) only after the hardware checks in
block-write.md and fast-read.md, ideally rebuilt with the pinned GCC 4.9.3 toolchain first.

## WinUSB candidates (GCC 15, never run on a robot)

`--winusb-candidate` applies `firmware/winusb.patch` last, on any stack: Microsoft OS 2.0 descriptors so
Windows binds WinUSB to the loader by itself ([winusb.md](../firmware/winusb.md)). Two candidates, both
built with the GCC 15 method above, entry payloads rebuilt with arm-none-eabi-gcc 14:

- `assets/winusb-candidate/`: the shipping stack plus WinUSB only (`--file-level-candidate
  --dfu-queue-candidate --winusb-candidate`), the smallest change for Windows users. 419,472 bytes padded
  (raw 419,469), SHA-256 `8abfe9c6ab17a34ec2207a2ac0e46fd2761c1a6575e214d1b5080fbe5d4f849d`
  (the same method without WinUSB gives 415,264 bytes; most of the difference is the 4 KiB-aligned
  secure section moving). `dfu_stage2.bin` 10,008 bytes, `e01183677f596b6c…`.
- `assets/winusb-fast-read-candidate/`: block mailbox, fast read and WinUSB (`... --block-rpc-candidate
  --fast-read-candidate --winusb-candidate`). 424,432 bytes padded (raw 424,421), SHA-256
  `783a89a3a78be69e60b96e9c1e04dd964da6ecc4c778dbc88a5176e338f93f04`. `dfu_stage2.bin` 10,008 bytes,
  `ddaf7a22cfba07e6…`.

On branch `modjibo-test` (a test build Zane asked for, not a release) `assets/winusb-fast-read-candidate/` is
the default: copied to `assets/loader.bin`, `assets/manifest.json` and `assets/entry-payloads`, with
`scripts/package.py`'s pin moved to it. The hardware-tested shipping loader (432,064 bytes, `7105edf6…`) and
its entry payloads are kept in `assets/shipping-loader/`; copy them back over `assets/` and restore the pin to
go back.

The script enables the file RPC and eMMC-CID USB serial, then checks that the file RPC object was compiled. Its protocol and supported ext4 layouts are described in [the file-level protocol](../firmware/file-level-protocol.md).

The ShofEL entry helper checks the loader's exact size and SHA-256 before transferring it. Build the matching helper with:

```sh
python3 scripts/build_file_level_entry.py --loader assets/loader.bin \
  --out .build/file-level-entry
```

The builder checks the image against its manifest, starts from the pinned ShofEL source commit, applies the stage-2 patch, replaces the stage-2 size and hash, and runs the ShofEL tests. A matching local build is reused. The previous loader entered DFU on Moth and passed a direct mode-file write and metadata readback. On 2026-09-28 this build entered DFU and passed pipelined reads at 4, 8, 16 and 32 KiB, queued 16 and 32 KiB var writes checked by readback, dfu-util 0.9 reads, the GPT probe and a file-RPC stat. File-RPC writes, Wi-Fi file writes and full updates have not yet run on it.

## Stage-2 first-word check and the GCC 4.9.3 candidate (never run on a robot)

Stage-2 accepts a staged loader only if its first word equals `DFU_STAGE2_VECTOR_WORD` (ack
`0x80000005` otherwise). That word is the SPL's `b reset`, and it depends on the toolchain, not the
patches: the pinned Buildroot 2015.11 build aligns `reset` to 32 bytes (`0xEA000016`), every other
toolchain tried here (Ubuntu GCC 15, ARM Embedded GCC 4.9.3) does not (`0xEA00000F`). The GCC 14
stage-2 built for the GCC 15 candidates still checked `0xEA000016`, which is why that robot try ended
in "did not confirm" and a reset to APX. `build_file_level_entry.py` now takes the word from the loader.

The shipped stage-2 binary has four loader-dependent spots (size at 0x358, size-1 loop end at 0x370,
first word at 0x37C, SHA-256 at 0x1C10). Patching only the size and hash leaves the loop expecting
the old length, so stage-2 waits forever for one more chunk (the second robot try: no final ack, no
reset). `scripts/retarget_stage2.py LOADER OUT` patches all four; `scripts/stage2_emulate.py STAGE2
LOADER launch` (`pip install unicorn`) runs the receive path against the real host protocol and must
print `final: COMPLETE`.

`assets/winusb-fast-read-gcc49-candidate/` (now the default on `modjibo-test`) is the WinUSB + block
mailbox + fast read stack built with GCC 4.9.3 (ARM Embedded 4.9-2015q3, from Launchpad; needs
`libc6-i386`) and dtc 1.4.1 through a fake `--host` directory: 437,248 bytes padded, SHA-256
`efb2e69b2a5feb90acfa26088cf8bc59f676ad07fe38d066392e16d03123c318`, with the retargeted shipping
stage-2 (`2c5d9cd7…`). It reproduces byte for byte with `--file-level-candidate --dfu-queue-candidate
--block-rpc-candidate --fast-read-candidate --winusb-candidate`; the fast read also serves `recovery`
(the only partition of a full backup it lacked; the 437,216-byte `94ba4269…` build before it did not). Booted
on a robot (read-only). Replaced by cand2 (`firmware/fast-read.patch` as of 3b6772d: no 1 ms tegra_mmc wait, hashing
during eMMC DMA, bulk writes, `reserve_noncached()`): 441,504 bytes, `53564bd6…`, stage-2 `b184300c…`; on a robot
(CPU USB port) fast read 29-30 MiB/s, fast write 17-23 MiB/s, identical rewrites verified. Replaced by cand4: write chunks of up to 16 x 128 KiB (request byte 48) in three static 2 MiB
buffers (malloc can't hold them: dfu_mmc's 32 MiB file buffer leaves under 4 MiB of the pool, so cand3's memalign
failed and the fast interface was missing): 441,504 bytes, `f4585026…`, stage-2 `df6323a9…`; on a robot fast write 26-28
MiB/s per 128 MiB, 21.8 MiB/s for 1 GiB, identical rewrites verified. `assets/gpt-once-candidate/` (cand5, NOT on a robot yet, not the default) is cand4 plus the fast read checking
each partition against the GPT once per loader run instead of ~255 GPT reads per request (fast-read.md): 441,520
bytes, `577d1ff8…`, stage-2 `fd287d25…` (`stage2_emulate.py` COMPLETE). Same build line as cand4; that toolchain
rebuilt cand4 byte for byte from the previous patch. Robot test: load it, time a 4 KiB fast read (cand4 ~0.2 s).
`assets/shipping-gcc49-control/` is the shipping stack with the same toolchain
(432,176 bytes, `b4ab17c9…`, stage-2 `53478890…`), a control that separates toolchain problems from
patch problems. Neither is byte-identical to a Buildroot build.
