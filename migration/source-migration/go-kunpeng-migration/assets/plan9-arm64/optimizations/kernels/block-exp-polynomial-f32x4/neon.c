/* SPDX-License-Identifier: MulanPSL-2.0 */
#include "fp-block-poly.h"

void kp_block_exp_polynomial_f32x4(const float *x, int64_t n, float *dst, int64_t nd)
{
    (void)n;
    (void)nd;
    float32x4_t lo = kp_exp4(vld1q_f32(x));
    vst1q_f32(dst, lo);
}
