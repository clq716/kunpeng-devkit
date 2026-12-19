/* Ordered distances in the default IEEE environment. Do not enable fast math.
 * SPDX-License-Identifier: MulanPSL-2.0
 */
#ifndef KUNPENG_FP_DISTANCE_ORDER_H
#define KUNPENG_FP_DISTANCE_ORDER_H

#include "fp-pair.h"

static inline double kp_dist_fold(double a, double b, int maximum)
{
    return maximum ? (a > b ? a : b) : kp_pair_lane_f64(a, b, KP_PAIR_ADD);
}

/* Equal or unordered differences select the second subtraction (s - t).
 * In particular, the next MAX can replace an unordered partial result. */
static inline double kp_dist_step(double acc, double s, double t, int maximum)
{
    double d = kp_pair_lane_f64(s, t, KP_PAIR_SUB);
    return kp_dist_fold(acc, d < 0 ? -d : d, maximum);
}

static inline double kp_distance_order(const double *s, const double *t, int64_t n, int maximum)
{
    float64x2_t v = vdupq_n_f64(0);
    int64_t i = 0;
    for (; i + 1 < n; i += 2) {
        float64x2_t d = vabdq_f64(vld1q_f64(s + i), vld1q_f64(t + i));
        /* FMAX propagates any NaN to trigger a replay. FMAXNM would lose it. */
        v = maximum ? vmaxq_f64(v, d) : vaddq_f64(v, d);
    }
    double lo = vgetq_lane_f64(v, 0), hi = vgetq_lane_f64(v, 1);
    if (__builtin_expect(__builtin_isnan(lo + hi), 0)) {
        lo = hi = 0;
        for (int64_t j = 0; j < i; j += 2) {
            lo = kp_dist_step(lo, s[j], t[j], maximum);
            hi = kp_dist_step(hi, s[j + 1], t[j + 1], maximum);
        }
    } else if (maximum && i && lo == 0) {
        /* Absolute difference cleared the sign. The last even lane wins a tie. */
        lo = s[i - 2] - t[i - 2];
    }
    if (i < n)
        lo = kp_dist_step(lo, s[i], t[i], maximum);
    return kp_dist_fold(hi, lo, maximum);
}

#endif
