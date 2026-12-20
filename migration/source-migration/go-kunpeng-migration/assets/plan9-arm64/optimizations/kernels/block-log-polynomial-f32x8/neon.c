/* SPDX-License-Identifier: MulanPSL-2.0 */
#include "fp-block-poly.h"

void kp_block_log_polynomial_f32x8(const float *x, int64_t n, float *dst, int64_t nd)
{
    (void)n;
    (void)nd;
    float32x4_t lo = kp_log4(vld1q_f32(x));
    float32x4_t hi = kp_log4(vld1q_f32(x + 4));
    vst1q_f32(dst, lo);
    vst1q_f32(dst + 4, hi);
}
