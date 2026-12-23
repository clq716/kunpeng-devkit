#include <stdint.h>
#include "elementwise_ops.h"

void ArithConstF32Scalar(float *dst, int64_t dlen, const float *a, int64_t alen, float c, int64_t op) {
    kp_arith_const_f32_scalar(dst, a, c, dlen < alen ? dlen : alen, op);
}
