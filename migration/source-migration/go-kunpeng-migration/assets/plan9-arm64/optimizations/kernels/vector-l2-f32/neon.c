#include <stdint.h>
#include "numeric_ops.h"

float L2SqF32NEON(const float *a, int64_t alen, const float *b, int64_t blen) {
    int64_t n = alen < blen ? alen : blen;
    return kp_l2_sq_f32_neon(a, b, n);
}
