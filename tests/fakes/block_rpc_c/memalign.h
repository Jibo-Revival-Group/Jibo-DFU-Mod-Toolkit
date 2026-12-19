#pragma once
#define ALLOC_CACHE_ALIGN_BUFFER(type, name, size) type name[size] __attribute__((aligned(64)))
