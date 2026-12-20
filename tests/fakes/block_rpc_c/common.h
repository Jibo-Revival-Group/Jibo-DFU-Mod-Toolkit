/* Host stubs so firmware/block-rpc.patch's jibo_block_rpc.c compiles in tests/test_block_rpc.py. */
#pragma once
#include <stdint.h>
#include <string.h>
typedef uint8_t u8;
typedef uint32_t u32;
typedef unsigned long long lbaint_t;
typedef unsigned long ulong;
typedef uint64_t u64;
ulong timer_get_us(void);
