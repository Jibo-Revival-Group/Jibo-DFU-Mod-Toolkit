#pragma once
typedef struct { lbaint_t start, size; ulong blksz; unsigned char name[32]; } disk_partition_t;
struct blk_desc;
int part_get_info(struct blk_desc *dev, int part, disk_partition_t *info);
