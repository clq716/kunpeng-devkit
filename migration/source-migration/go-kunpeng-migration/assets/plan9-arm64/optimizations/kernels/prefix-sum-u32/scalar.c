#include <stdint.h>
#include "codec_ops.h"

void PrefixSumU32Scalar(uint32_t *dst, int64_t dlen, const uint32_t *src, int64_t slen, uint32_t init) {
    int64_t n = dlen < slen ? dlen : slen;
    kp_prefix_sum_u32_scalar(dst, src, n, init);
}
