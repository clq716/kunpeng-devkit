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
    /* Adding nonnegative lanes and using propagating maxima keeps any
     * unordered input visible. Only the replay must reproduce its payload. */
    float64x2_t v = vdupq_n_f64(0);
    int64_t i = 0;
    if (maximum) {
        float64x2_t b = v, c = v, d = v;
        for (; i <= n - 8; i += 8) {
            v = vmaxq_f64(v, vabdq_f64(vld1q_f64(s + i), vld1q_f64(t + i)));
            b = vmaxq_f64(b, vabdq_f64(vld1q_f64(s + i + 2), vld1q_f64(t + i + 2)));
            c = vmaxq_f64(c, vabdq_f64(vld1q_f64(s + i + 4), vld1q_f64(t + i + 4)));
            d = vmaxq_f64(d, vabdq_f64(vld1q_f64(s + i + 6), vld1q_f64(t + i + 6)));
        }
        v = vmaxq_f64(vmaxq_f64(v, b), vmaxq_f64(c, d));
    }
#pragma clang loop unroll(disable)
    for (; i <= n - 2; i += 2) {
        float64x2_t delta = vabdq_f64(vld1q_f64(s + i), vld1q_f64(t + i));
        v = maximum ? vmaxq_f64(v, delta) : vaddq_f64(v, delta);
    }
    if (i < n) {
        float64x2_t zero = vdupq_n_f64(0);
        float64x2_t delta = vabdq_f64(vld1q_lane_f64(s + i, zero, 0), vld1q_lane_f64(t + i, zero, 0));
        v = maximum ? vmaxq_f64(v, delta) : vaddq_f64(v, delta);
    }
    double value = maximum ? vmaxvq_f64(v) : vaddvq_f64(v);
    if (__builtin_expect(value == value, 1)) {
        /* ABS clears -0. If every pair tied, the last even lane wins. */
        if (maximum && n && value == 0) {
            int64_t last = (n - 1) & ~INT64_C(1);
            return s[last] - t[last];
        }
        return value;
    }
    double lo = 0, hi = 0;
    for (i = 0; i <= n - 2; i += 2) {
        lo = kp_dist_step(lo, s[i], t[i], maximum);
        hi = kp_dist_step(hi, s[i + 1], t[i + 1], maximum);
    }
    if (i < n)
        lo = kp_dist_step(lo, s[i], t[i], maximum);
    return kp_dist_fold(hi, lo, maximum);
}

#endif
