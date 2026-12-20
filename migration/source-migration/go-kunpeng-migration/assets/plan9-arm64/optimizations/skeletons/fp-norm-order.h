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

/* Final value: hardware square root of the scaled sum, times the scale.
 * The infinity mask applies first, the NaN mask second, so any NaN wins. */
static inline double kp_norm_finish(double sumsq, double scale, int inf_seen, int nan_seen) {
    double res = vget_lane_f64(vsqrt_f64(vdup_n_f64(sumsq)), 0) * scale;
    if (inf_seen) {
        res = kp_norm_inf();
    }
    if (nan_seen) {
        res = kp_norm_nan();
    }
    return res;
}

/* Ordered norm over n elements spaced inc elements apart, n at least 1.
 * Leading zeros are skipped so the first divide cannot see a zero scale, a
 * NaN before the first nonzero returns NaN immediately, and the first
 * nonzero element is read once more by the main loop without advancing. */
static inline double kp_norm_ordered(const double *x, uint64_t n, uint64_t inc) {
    const double *p = x;
    uint64_t left = n;
    double scale = 0.0;
    double sumsq = 1.0;
    int inf_seen = 0;
    int nan_seen = 0;
#pragma clang loop vectorize(disable) interleave(disable) unroll(disable)
    while (left != 0) {
        double v = *p;
        if (v != v) {
            return kp_norm_nan();
        }
        if (v != 0.0) {
            break;
        }
        left--;
        if (left) p += inc;
    }
    if (left == 0) {
        return 0.0;
    }
#pragma clang loop vectorize(disable) interleave(disable) unroll(disable)
    while (left != 0) {
        double v = *p;
        int is_nan = v != v;
        double a = __builtin_fabs(v);
        int is_inf = a == kp_norm_inf();
        nan_seen |= is_nan;
        inf_seen |= is_inf;
        sumsq = kp_norm_scale_step(sumsq, &scale, a);
        left--;
        if (left) p += inc;
    }
    return kp_norm_finish(sumsq, scale, inf_seen, nan_seen);
}

/* Same ordered norm over the rounded differences x[i] - y[i], n at least 1.
 * A NaN difference before the first nonzero difference returns NaN
 * immediately, and leading zero differences are skipped. */
static inline double kp_norm_distance_ordered(const double *x, const double *y, int64_t n) {
    const double *xp = x;
    const double *yp = y;
    int64_t left = n;
    double scale = 0.0;
    double sumsq = 1.0;
    int inf_seen = 0;
    int nan_seen = 0;
#pragma clang loop vectorize(disable) interleave(disable) unroll(disable)
    while (left != 0) {
        double d = *xp - *yp;
        if (d != d) {
            return kp_norm_nan();
        }
        if (d != 0.0) {
            break;
        }
        xp++;
        yp++;
        left--;
    }
    if (left == 0) {
        return 0.0;
    }
#pragma clang loop vectorize(disable) interleave(disable) unroll(disable)
    while (left != 0) {
        double d = *xp - *yp;
        int is_nan = d != d;
        double a = __builtin_fabs(d);
        int is_inf = a == kp_norm_inf();
        nan_seen |= is_nan;
        inf_seen |= is_inf;
        sumsq = kp_norm_scale_step(sumsq, &scale, a);
        xp++;
        yp++;
        left--;
    }
    return kp_norm_finish(sumsq, scale, inf_seen, nan_seen);
}

#endif
