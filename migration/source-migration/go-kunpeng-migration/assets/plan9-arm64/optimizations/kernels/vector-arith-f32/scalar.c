#include <stdint.h>
#include "elementwise_ops.h"

void ArithF32Scalar(float *dst, int64_t dlen, const float *a, int64_t alen, const float *b, int64_t blen, int64_t op) {
    int64_t n = dlen < alen ? dlen : alen;
    if (blen < n) n = blen;
    kp_arith_f32_scalar(dst, a, b, n, op);
}
