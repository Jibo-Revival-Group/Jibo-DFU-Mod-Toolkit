/* An in-memory eMMC and GPT for jibo_fast_read.c; SHA-256 comes from the Python test (hashlib). */
#include <common.h>
#include <blk.h>
#include <part.h>
#include <u-boot/sha256.h>
#include <jibo_fast_read.h>

static void (*sha_starts)(void);
static void (*sha_update)(const unsigned char *, unsigned int);
static void (*sha_finish)(unsigned char *);
static u8 *disk;
static lbaint_t fail_sector;
static disk_partition_t table[16];
static int parts, part_reads;
static struct blk_desc dev;
static struct jibo_fast_read stream;

void harness_init(void (*starts)(void), void (*update)(const unsigned char *, unsigned int),
		  void (*finish)(unsigned char *), u8 *data, lbaint_t sectors, lbaint_t fail)
{
	sha_starts = starts; sha_update = update; sha_finish = finish;
	disk = data; dev.lba = sectors; dev.blksz = 512; fail_sector = fail; parts = 0;
}

void harness_partition(const char *name, lbaint_t start, lbaint_t size)
{
	memset(&table[parts], 0, sizeof(table[parts]));
	strncpy((char *)table[parts].name, name, sizeof(table[parts].name) - 1);
	table[parts].start = start; table[parts].size = size; table[parts].blksz = 512;
	parts++;
}

int part_get_info(struct blk_desc *d, int part, disk_partition_t *info)
{
	part_reads++;	/* on the robot each call reads and checks the whole GPT */
	if (part < 1 || part > parts)
		return -1;
	*info = table[part - 1];
	return 0;
}

void sha256_starts(sha256_context *ctx) { sha_starts(); }
void sha256_update(sha256_context *ctx, const uint8_t *input, uint32_t length) { sha_update(input, length); }
void sha256_finish(sha256_context *ctx, uint8_t digest[32]) { sha_finish(digest); }

unsigned long timer_get_us(void) { return 0; }

/* The eMMC driver runs the hook while it waits for DMA; a few turns per transfer. */
static void dma_wait(void)
{
	int i;

	for (i = 0; i < 5 && jibo_mmc_wait_hook; ++i)
		jibo_mmc_wait_hook();
}

unsigned long blk_dread(struct blk_desc *d, lbaint_t start, lbaint_t count, void *buf)
{
	if (d != &dev || start + count > dev.lba || (fail_sector >= start && fail_sector < start + count))
		return 0;
	dma_wait();
	memcpy(buf, disk + start * 512, count * 512);
	return count;
}

unsigned long blk_dwrite(struct blk_desc *d, lbaint_t start, lbaint_t count, const void *buf)
{
	if (d != &dev || start + count > dev.lba || (fail_sector >= start && fail_sector < start + count))
		return 0;
	memcpy(disk + start * 512, buf, count * 512);
	dma_wait();
	return count;
}

void harness_start(const u8 *request, unsigned int len) { jibo_fast_read_start(&stream, &dev, request, len); }
unsigned int harness_next(u8 *buf) { return jibo_fast_read_next(&stream, buf); }
void harness_write(const u8 *buf, unsigned int len) { jibo_fast_write_chunk(&stream, buf, len); }
int harness_part_reads(void) { return part_reads; }
