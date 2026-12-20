/* SPDX-License-Identifier: MulanPSL-2.0 */
#define KP_BITS 64
#define KP_WIDE 0
#define KP_DOT 1
#include "fp-two-acc.h"

double kp_ordered_two_dot_f64_128(const double *x, int64_t n, const double *y, int64_t ny)
{
    (void)ny;
    return kp_two_acc(x, y, n);
}
