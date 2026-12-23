#include <stdint.h>
#include "elementwise_ops.h"

void ArithConstF32NEON(float *dst, int64_t dlen, const float *a, int64_t alen, float c, int64_t op) {
    kp_arith_const_f32_neon(dst, a, c, dlen < alen ? dlen : alen, op);
}
