#include <stdint.h>
#include "quant_ops.h"

float kp_vec_dot_f32_u8_scalar(const float *a, int64_t alen, const uint8_t *b, int64_t blen) {
    int64_t n = alen < blen ? alen : blen;
    return kp_dot_f32_u8_scalar(a, b, n);
}
