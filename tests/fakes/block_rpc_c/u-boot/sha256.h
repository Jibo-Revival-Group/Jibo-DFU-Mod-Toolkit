#pragma once
#define CHUNKSZ_SHA256 (64 * 1024)
void sha256_csum_wd(const unsigned char *input, unsigned int ilen, unsigned char *output, unsigned int chunk_sz);
