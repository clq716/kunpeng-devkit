#include <stdint.h>
#include "numeric_ops.h"

void AddF32NEON(float *dst, int64_t dlen, const float *a, int64_t alen, const float *b, int64_t blen) {
    int64_t n = dlen < alen ? dlen : alen;
    if (blen < n) n = blen;
    kp_vadd_f32_neon(dst, a, b, n);
}
