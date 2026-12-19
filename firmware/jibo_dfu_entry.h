/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Dedicated recovery entry for Jibo's 2016 T124 U-Boot tree. */
#include <mmc.h>
#include <part.h>
#include <watchdog.h>

#ifdef CONFIG_JIBO_DFU_CID_SERIAL
#include <g_dnl.h>
#endif

/* dfu_mmc stores raw-area lengths as signed 32-bit byte counts. */
#define JIBO_DFU_MAX_CHUNK_BLOCKS 0x200000ULL /* 1 GiB at 512 bytes/LBA */
#define JIBO_DFU_MAX_SKILLS_CHUNKS 1000

#ifdef CONFIG_JIBO_DFU_FILE_RPC
static int jibo_dfu_file_partition_name_ok(const char *name)
{
	return !strcmp(name, "rootfsA") || !strcmp(name, "rootfsB") ||
		!strcmp(name, "services") || !strcmp(name, "skills") ||
		!strcmp(name, "var");
}
#endif

#ifdef CONFIG_JIBO_DFU_CID_SERIAL
/* Make the USB serial stable across file edits so backups bind to this eMMC. */
static int jibo_dfu_set_cid_serial(struct mmc *mmc)
{
	char serial[40];

	if (!(mmc->cid[0] | mmc->cid[1] | mmc->cid[2] | mmc->cid[3]))
		return -1;
	if (snprintf(serial, sizeof(serial), "%08x%08x%08x%08x",
		     mmc->cid[0], mmc->cid[1], mmc->cid[2], mmc->cid[3]) != 32)
		return -1;
	g_dnl_set_serialnumber(serial);
	return 0;
}
#endif

static int jibo_dfu_name_ok(const unsigned char *name)
{
	int i;
	for (i = 0; i < 32 && name[i]; ++i) {
		unsigned char c = name[i];
		if (!((c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') ||
		      (c >= '0' && c <= '9') || c == '_' || c == '-'))
			return 0;
	}
	return i > 0 && i < 32;
}

static void jibo_dfu_entry(void)
{
	struct mmc *mmc;
	disk_partition_t info;
	char alternatives[8192], entry[128];
	int i, n;
	size_t used;
	lbaint_t offset, count;

	puts("Jibo RAM DFU v1: existing GPT; no boot/environment writes\n");
	/* Never execute persisted preboot/bootcmd or an embedded flasher command. */
	mmc = find_mmc_device(0);
	if (!mmc || mmc_init(mmc) ||
	    blk_select_hwpart_devnum(IF_TYPE_MMC, 0, 0))
		goto failed;
#ifdef CONFIG_JIBO_DFU_CID_SERIAL
	if (jibo_dfu_set_cid_serial(mmc))
		goto failed;
#endif
	if (mmc->block_dev.blksz != 512 || mmc->block_dev.lba < 34 ||
	    (unsigned long long)mmc->block_dev.lba > 0xffffffffULL)
		goto failed;
	/* Marker/GPT header and complete user area are upload-only; see backend patch. */
	n = snprintf(alternatives, sizeof(alternatives), "jibo-dfu-v1 raw 0 34");
	if (n < 0 || n >= sizeof(alternatives))
		goto failed;
	used = n;
#ifdef CONFIG_JIBO_DFU_FILE_RPC
	n = snprintf(entry, sizeof(entry), ";jibo-file-v1 raw 0 34");
	if (n < 0 || n >= sizeof(entry) || used + n >= sizeof(alternatives))
		goto failed;
	memcpy(alternatives + used, entry, n + 1);
	used += n;
#endif
#ifdef CONFIG_JIBO_DFU_QUEUE
	/* Read-only marker: queued DFU requests and 32 KiB blocks are safe. */
	n = snprintf(entry, sizeof(entry), ";jibo-dfu-queue-v1 raw 0 34");
	if (n < 0 || n >= sizeof(entry) || used + n >= sizeof(alternatives))
		goto failed;
	memcpy(alternatives + used, entry, n + 1);
	used += n;
#endif
#ifdef CONFIG_JIBO_DFU_BLOCK_RPC
	/* Read-only marker: jibo-block-<partition>-in/-out mailboxes exist. */
	n = snprintf(entry, sizeof(entry), ";jibo-block-v1 raw 0 34");
	if (n < 0 || n >= sizeof(entry) || used + n >= sizeof(alternatives))
		goto failed;
	memcpy(alternatives + used, entry, n + 1);
	used += n;
#endif
#ifdef CONFIG_JIBO_DFU_FAST_READ
	/* Read-only marker: the vendor bulk interface (f_jibo_fast_read.c) exists. */
	n = snprintf(entry, sizeof(entry), ";jibo-fast-read-v1 raw 0 34");
	if (n < 0 || n >= sizeof(entry) || used + n >= sizeof(alternatives))
		goto failed;
	memcpy(alternatives + used, entry, n + 1);
	used += n;
#endif
	/* This old DFU stack has signed 32-bit lengths. Use <=1 GiB chunks. */
	for (offset = 0, i = 0; offset < mmc->block_dev.lba; offset += count, ++i) {
		count = mmc->block_dev.lba - offset;
		if (count > JIBO_DFU_MAX_CHUNK_BLOCKS)
			count = JIBO_DFU_MAX_CHUNK_BLOCKS;
		n = snprintf(entry, sizeof(entry), ";emmc-%03d raw 0x%llx 0x%llx",
			i, (unsigned long long)offset, (unsigned long long)count);
		if (n < 0 || n >= sizeof(entry) || used + n >= sizeof(alternatives))
			goto failed;
		memcpy(alternatives + used, entry, n + 1);
		used += n;
	}
	for (i = 1; i <= 128; ++i) {
		if (part_get_info(&mmc->block_dev, i, &info))
			continue;
		if (!jibo_dfu_name_ok(info.name) || !info.size ||
		    info.blksz != 512 || info.start >= mmc->block_dev.lba ||
		    info.size > mmc->block_dev.lba - info.start ||
		    !strncmp((char *)info.name, "emmc-", 5) ||
		    !strcmp((char *)info.name, "jibo-dfu-v1"))
			continue;
#ifdef CONFIG_JIBO_DFU_FILE_RPC
		if (jibo_dfu_file_partition_name_ok((char *)info.name)) {
			n = snprintf(entry, sizeof(entry),
				     ";jibo-file-%s-in ext4 0 %d;"
				     "jibo-file-%s-out ext4 0 %d",
				     info.name, i, info.name, i);
			if (n < 0 || n >= sizeof(entry) ||
			    used + n >= sizeof(alternatives))
				goto failed;
			memcpy(alternatives + used, entry, n + 1);
			used += n;
#ifdef CONFIG_JIBO_DFU_BLOCK_RPC
			/* Same partitions and alt shape as the file RPC. */
			n = snprintf(entry, sizeof(entry),
				     ";jibo-block-%s-in ext4 0 %d;"
				     "jibo-block-%s-out ext4 0 %d",
				     info.name, i, info.name, i);
			if (n < 0 || n >= sizeof(entry) ||
			    used + n >= sizeof(alternatives))
				goto failed;
			memcpy(alternatives + used, entry, n + 1);
			used += n;
#endif
		}
#endif
		/* Large skills partitions need bounded raw slices. */
		if (!strcmp((char *)info.name, "skills") &&
		    info.size > 0x3fffff) {
			lbaint_t skill_offset, skill_count;
			int chunk;

			for (skill_offset = 0, chunk = 0;
			     skill_offset < info.size;
			     skill_offset += skill_count, ++chunk) {
				if (chunk >= JIBO_DFU_MAX_SKILLS_CHUNKS)
					goto failed;
				skill_count = info.size - skill_offset;
				if (skill_count > JIBO_DFU_MAX_CHUNK_BLOCKS)
					skill_count = JIBO_DFU_MAX_CHUNK_BLOCKS;
				n = snprintf(entry, sizeof(entry),
					     ";skills-%03d raw 0x%llx 0x%llx",
					     chunk,
					     (unsigned long long)(info.start + skill_offset),
					     (unsigned long long)skill_count);
				if (n < 0 || n >= sizeof(entry) ||
				    used + n >= sizeof(alternatives))
					goto failed;
				memcpy(alternatives + used, entry, n + 1);
				used += n;
			}
			continue;
		}
		if (info.size > 0x3fffff)
			continue;
		n = snprintf(entry, sizeof(entry), ";%s part 0 %d", info.name, i);
		if (n < 0 || n >= sizeof(entry) || used + n >= sizeof(alternatives))
			goto failed;
		memcpy(alternatives + used, entry, n + 1);
		used += n;
	}
	if (setenv("dfu_alt_info", alternatives))
		goto failed;
	for (;;) {
		/* A detach without reset returns here; remain in recovery. */
		if (run_command("dfu 0 mmc 0", 0))
			goto failed;
		WATCHDOG_RESET();
	}
failed:
	puts("DFU initialization failed. Reset into RCM to retry.\n");
	for (;;) {
		WATCHDOG_RESET();
		udelay(1000);
	}
}
