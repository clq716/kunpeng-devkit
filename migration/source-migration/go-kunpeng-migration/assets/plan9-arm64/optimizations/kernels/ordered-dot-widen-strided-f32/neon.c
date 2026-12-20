/* Strided binary32 dot products widened to binary64 before multiplying, with
 * separate multiply and add rounding. Default IEEE environment, gradual
 * underflow. Do not use fast math.
 * SPDX-License-Identifier: MulanPSL-2.0
 */
#include "fp-dot-order.h"

/* floor(n/4) leading terms split into the even and odd lanes, each lane in
 * element order; lanes merge only when n >= 4, then the remaining terms are
 * added in order. Every multiplicand widens to binary64 before multiplying.
 * IEEE conversion quiets signaling NaNs while preserving their sign and high
 * payload bits (default FP environment). Only dereference actual indices.
 * Unsigned addition preserves decreasing and zero steps. Callers prove start
 * and end bounds before selection. */
static inline __attribute__((always_inline)) double
kp_wide_stride(const float *x, const float *y, uintptr_t n, uintptr_t dx, uintptr_t dy,
        uintptr_t ix, uintptr_t iy, int replay) {
    /* acc[0] is the even lane, acc[1] the odd lane; both start at +0. */
    float64x2_t acc = vdupq_n_f64(0);
    uintptr_t m = n & ~(uintptr_t)3;
    if (dx == 1 && dy == 1) {
        for (uintptr_t c = 0; m - c >= 4; c += 4) {
            acc = kp_dot_pair(acc, vcvt_f64_f32(vld1_f32(x + ix)), vcvt_f64_f32(vld1_f32(y + iy)), replay);
            acc = kp_dot_pair(acc, vcvt_f64_f32(vld1_f32(x + ix + 2)), vcvt_f64_f32(vld1_f32(y + iy + 2)), replay);
            ix += 4; iy += 4;
        }
    } else {
        for (uintptr_t c = 0; m - c >= 2; c += 2) {
            acc[0] = kp_dot_step(acc[0], (double)x[ix], (double)y[iy], replay);
            ix += dx; iy += dy;
            acc[1] = kp_dot_step(acc[1], (double)x[ix], (double)y[iy], replay);
            ix += dx; iy += dy;
        }
    }
    double r = acc[0];
    if (m) r = kp_dot_fold(acc[0], acc[1], replay);
    for (uintptr_t t = m; t < n; ++t) {
        r = kp_dot_step(r, (double)x[ix], (double)y[iy], replay);
        ix += dx; iy += dy;
    }
    return r;
}

double kp_ordered_dot_widen_strided_f32(const float *x, int64_t nx, const float *y, int64_t ny,
        uintptr_t n, uintptr_t dx, uintptr_t dy, uintptr_t ix, uintptr_t iy)
{
    (void)nx;
    (void)ny;
    double r = kp_wide_stride(x, y, n, dx, dy, ix, iy, 0);
    if (__builtin_expect(__builtin_isnan(r), 0))
        return kp_wide_stride(x, y, n, dx, dy, ix, iy, 1);
    return r;
}
