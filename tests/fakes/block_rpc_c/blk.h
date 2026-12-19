#pragma once
struct blk_desc { int unused; };
unsigned long blk_dread(struct blk_desc *dev, lbaint_t start, lbaint_t count, void *buf);
unsigned long blk_dwrite(struct blk_desc *dev, lbaint_t start, lbaint_t count, const void *buf);
