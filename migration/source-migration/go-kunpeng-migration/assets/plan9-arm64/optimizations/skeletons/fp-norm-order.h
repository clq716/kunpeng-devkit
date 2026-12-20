/* Ordered norm with a running scale in the default IEEE environment. Do not
 * enable fast math. The rescaling keeps two consecutive multiplies, and any
 * NaN sample wins over infinity at the end.
 * SPDX-License-Identifier: MulanPSL-2.0
 */
#ifndef KUNPENG_FP_NORM_ORDER_H
#define KUNPENG_FP_NORM_ORDER_H

#include <arm_neon.h>
#include "fp-map-order.h"

static inline double kp_norm_nan(void) {
    kp_float64 r = {.bits = 0xfff8000000000000ull};
    return r.value;
}

static inline double kp_norm_inf(void) {
    kp_float64 r = {.bits = 0x7ff0000000000000ull};
    return r.value;
}

/* One ordered scaling step for the magnitude a against the running scale.
 * A larger magnitude rescales the accumulated sum with two separate
 * multiplies, never one squared factor, and takes over as the scale; a
 * smaller or equal magnitude divides by the scale and squares once. NaN
 * compares false and takes the divide path. */
static inline double kp_norm_scale_step(double sumsq, double *scale, double a) {
#pragma clang fp contract(off)
    if (a > *scale) {
        double r = *scale / a;
        sumsq = sumsq * r;
        sumsq = sumsq * r;
        sumsq = sumsq + 1.0;
        *scale = a;
    } else {
        double q = a / *scale;
        q = q * q;
        sumsq = sumsq + q;
    }
    return sumsq;
}


/* Seed with the first nonzero magnitude. The original update starts at
 * scale=+0, ssq=1, so division and both rounded products give +0 and
 * leave ssq=1. For a single sample sqrt(1)*abs(v) is exact. */
static inline double kp_norm_samples(const double *x, const double *y, uint64_t n, uint64_t inc) {
    double scale = 0.0;
    double sumsq = 1.0;
    uint64_t i = 0;
    while (i < n) {
        double v = y ? x[i] - y[i] : x[i * inc];
        ++i;
        if (v != v) return kp_norm_nan();
        scale = __builtin_fabs(v);
        if (scale != 0.0) break;
    }
    if (i == n) return scale;
    int nan_seen = 0;
#pragma clang loop vectorize(disable) interleave(disable) unroll(disable)
    for (; i < n; ++i) {
        double v = y ? x[i] - y[i] : x[i * inc];
        nan_seen |= v != v;
        sumsq = kp_norm_scale_step(sumsq, &scale, __builtin_fabs(v));
    }
    if (nan_seen) return kp_norm_nan();
    if (scale == kp_norm_inf()) return scale;
    return vget_lane_f64(vsqrt_f64(vdup_n_f64(sumsq)), 0) * scale;
}

#endif
