/* SPDX-License-Identifier: MulanPSL-2.0 */
#define KP_BITS 64
#define KP_WIDE 1
#define KP_DOT 0
#include "fp-two-acc.h"

double kp_ordered_two_sum_f64_256(const double *x, int64_t n)
{
    return kp_two_acc(x, x, n);
}
