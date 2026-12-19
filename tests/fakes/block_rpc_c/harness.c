/* An in-memory eMMC for jibo_block_rpc_run; SHA-256 comes from the Python test (hashlib). */
#include <common.h>
#include <blk.h>
#include <part.h>
#include <jibo_block_rpc.h>

static void (*sha)(const unsigned char *, unsigned int, unsigned char *);
static u8 *disk;
static lbaint_t disk_sectors;
static int drop_writes, fail_writes;

void harness_init(void (*fn)(const unsigned char *, unsigned int, unsigned char *),
		  u8 *data, lbaint_t sectors, int drop, int fail)
{
	sha = fn; disk = data; disk_sectors = sectors; drop_writes = drop; fail_writes = fail;
}

void sha256_csum_wd(const unsigned char *input, unsigned int ilen, unsigned char *output, unsigned int chunk_sz)
{
	sha(input, ilen, output);
}

unsigned long blk_dread(struct blk_desc *dev, lbaint_t start, lbaint_t count, void *buf)
{
	if (start + count > disk_sectors)
		return 0;
	memcpy(buf, disk + start * 512, count * 512);
	return count;
}

unsigned long blk_dwrite(struct blk_desc *dev, lbaint_t start, lbaint_t count, const void *buf)
{
	if (fail_writes || start + count > disk_sectors)
		return 0;
	if (!drop_writes)
		memcpy(disk + start * 512, buf, count * 512);
	return count;
}

int harness_run(lbaint_t start, lbaint_t size, const u8 *request, unsigned int request_len,
		u8 *response, unsigned int capacity, unsigned int *response_len)
{
	struct blk_desc dev;
	disk_partition_t part = { start, size, 512 };

	return jibo_block_rpc_run(&dev, &part, request, request_len, response, capacity, response_len);
}
