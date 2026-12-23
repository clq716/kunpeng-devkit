#include <stdint.h>
#include "sequence_ops.h"

void PlaneMergeScalar(uint8_t *dst, int64_t dlen, const uint8_t *src, int64_t slen, int64_t width) {
    int64_t n = slen / width;
    if (dlen < n * width) return;
    kp_planes_merge_scalar(dst, src, n, width, 0);
}
