/* SPDX-License-Identifier: MulanPSL-2.0 */
#define KP_BITS 32
#define KP_WIDE 1
#define KP_DOT 1
#include "fp-two-acc.h"

float kp_ordered_two_dot_f32_256(const float *x, int64_t n, const float *y, int64_t ny)
{
    (void)ny;
    return kp_two_acc(x, y, n);
}
