#!/usr/bin/env python3
"""Point the hardware-tested shipping dfu_stage2.bin at another RAM loader.

Only the loader constants change. In the shipping binary (load address 0x4000E000) they are the
only words that depend on the loader (checked against its disassembly):
  0x358  image size     request check, chunk length, ACCEPTED ack
  0x370  image size - 1 end of the receive loop (left stale, stage-2 waits forever for one more chunk)
  0x37C  first word     the vector check before COMPLETE (0xEA000016 for the GCC 4.9.3 Buildroot build)
  0x1C10 SHA-256        stream and DRAM readback checks
usage: retarget_stage2.py LOADER OUT
"""
import hashlib
from pathlib import Path
import struct
import sys

ROOT = Path(__file__).resolve().parents[1]
SHIPPING = ROOT / "assets/shipping-loader/entry-payloads/dfu_stage2.bin"
SHIPPING_SHA256 = "708a8c62628f4c0d326b5d46bb5c03ce90abf7dad407f76ee843e343fd1db49e"
OLD_LOADER = ROOT / "assets/shipping-loader/loader.bin"


def retarget(stage2, old_loader, loader):
    stage2 = bytearray(stage2)
    for offset, old, new in (
            (0x358, len(old_loader), len(loader)),
            (0x370, len(old_loader) - 1, len(loader) - 1),
            (0x37C, old_loader[:4], loader[:4])):
        old = old if isinstance(old, bytes) else struct.pack("<I", old)
        new = new if isinstance(new, bytes) else struct.pack("<I", new)
        assert stage2.count(old) == 1 and stage2[offset:offset + 4] == old, hex(offset)
        stage2[offset:offset + 4] = new
    old_hash, new_hash = hashlib.sha256(old_loader).digest(), hashlib.sha256(loader).digest()
    assert stage2.count(old_hash) == 1 and stage2[0x1C10:0x1C30] == old_hash
    stage2[0x1C10:0x1C30] = new_hash
    return bytes(stage2)


def main():
    loader = Path(sys.argv[1]).read_bytes()
    if len(loader) % 16 or loader[3] != 0xEA:
        sys.exit("loader must be padded to 16 bytes and start with an ARM branch")
    stage2 = SHIPPING.read_bytes()
    if hashlib.sha256(stage2).hexdigest() != SHIPPING_SHA256:
        sys.exit("unexpected shipping dfu_stage2.bin")
    out = retarget(stage2, OLD_LOADER.read_bytes(), loader)
    assert retarget(out, loader, OLD_LOADER.read_bytes()) == stage2  # round trip
    Path(sys.argv[2]).write_bytes(out)
    print(sys.argv[2], len(out), hashlib.sha256(out).hexdigest())


if __name__ == "__main__":
    main()
