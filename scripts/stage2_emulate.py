#!/usr/bin/env python3

"""Run dfu_stage2.bin's receive_loader() in Unicorn (pip install unicorn) with a fake BootROM EP1 and the real host protocol.

usage: stage2_emulate.py STAGE2_BIN LOADER_BIN [launch]
Prints the final ack code, or HANG if stage-2 asks for more OUT data than the host sends.
"""
import hashlib, struct, sys
from unicorn import Uc, UC_ARCH_ARM, UC_MODE_THUMB, UC_HOOK_CODE
from unicorn.arm_const import *

BASE, RECEIVE_LOADER, AWAIT_FINAL = 0x4000E000, 0x4000E170, 0x4000E0B8
ROM_READ, ROM_WRITE, STOP = 0x106612, 0x1065C0, 0x00110000
ACK = {1: "ACCEPTED", 2: "CHUNK", 3: "COMPLETE", 0x80000001: "REJECTED", 0x80000002: "READ_FAILED",
       0x80000003: "HASH_FAILED", 0x80000004: "READBACK_FAILED", 0x80000005: "VECTOR_FAILED",
       0x80000006: "SPL_MEMORY_FAILED"}

stage2, loader = open(sys.argv[1], "rb").read(), open(sys.argv[2], "rb").read()
launch = len(sys.argv) > 3
req = b"JLD1" + struct.pack("<7I", 1, len(loader), 0x80108000, 0x80108000, 4096, 0, int(launch)) \
    + hashlib.sha256(loader).digest()
out = [req] + [loader[i:i + 4096] for i in range(0, len(loader), 4096)]
acks = []

uc = Uc(UC_ARCH_ARM, UC_MODE_THUMB)
uc.mem_map(0x100000, 0x20000)
uc.mem_write(ROM_READ & ~1, b"\x70\x47"); uc.mem_write(ROM_WRITE & ~1, b"\x70\x47")  # bx lr
uc.mem_write(STOP, b"\xfe\xe7")
uc.mem_map(0x40000000, 0x40000)
uc.mem_write(BASE, stage2)
uc.mem_map(0x80000000, 0x200000)  # SPL stack/malloc probes and the 0x80108000 image
uc.mem_map(0x60000000, 0x20000000)  # PMC/MC/EMC register windows, so probes don't fault


class Hang(Exception):
    pass


def hook(uc, addr, size, _):
    if addr == ROM_READ & ~1:
        buf, length, nx = (uc.reg_read(r) for r in (UC_ARM_REG_R0, UC_ARM_REG_R1, UC_ARM_REG_R2))
        if not out:
            raise Hang("stage-2 reads %d more OUT bytes after the host sent everything" % length)
        data = out.pop(0)[:length]
        uc.mem_write(buf, data); uc.mem_write(nx, struct.pack("<I", len(data)))
    elif addr == ROM_WRITE & ~1:
        buf, length = uc.reg_read(UC_ARM_REG_R0), uc.reg_read(UC_ARM_REG_R1)
        _, _, code, chunk, ln = struct.unpack("<4sIIII", uc.mem_read(buf, length))
        acks.append((code, chunk, ln))
    elif addr in (AWAIT_FINAL, STOP):
        uc.emu_stop()


uc.hook_add(UC_HOOK_CODE, hook, begin=0x100000, end=0x11FFFF)  # ROM stubs + STOP
uc.hook_add(UC_HOOK_CODE, hook, begin=AWAIT_FINAL, end=AWAIT_FINAL + 1)
uc.reg_write(UC_ARM_REG_SP, 0x4000D000)
uc.reg_write(UC_ARM_REG_R0, ROM_READ | 1); uc.reg_write(UC_ARM_REG_R1, ROM_WRITE | 1)
uc.reg_write(UC_ARM_REG_R2, 0x4000C000); uc.reg_write(UC_ARM_REG_R3, 0x80000000)
uc.reg_write(UC_ARM_REG_LR, STOP | 1)
try:
    uc.emu_start(RECEIVE_LOADER | 1, STOP, count=200_000_000)
    result = "no final ack" if not acks else ACK.get(acks[-1][0], hex(acks[-1][0]))
except Hang as error:
    result = "HANG: " + str(error)
chunks = sum(1 for a in acks if a[0] == 2)
dram_ok = bytes(uc.mem_read(0x80108000, len(loader))) == loader
print("chunks acked %d/%d, DRAM copy %s, final: %s" % (chunks, (len(loader) + 4095) // 4096,
      "ok" if dram_ok else "differs", result))
