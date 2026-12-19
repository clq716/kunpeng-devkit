/* Binary64 dot products with separate multiply and add rounding.
 * Default IEEE environment, gradual underflow. Do not use fast math.
 * SPDX-License-Identifier: MulanPSL-2.0
 */
#ifndef KUNPENG_FP_DOT_ORDER_H
#define KUNPENG_FP_DOT_ORDER_H

#include "fp-pair.h"

static inline __attribute__((always_inline)) double kp_dot_step(
        double sum, double x, double y, int replay) {
#pragma clang fp contract(off)
    if (!replay) return sum + x * y;
    return kp_pair_lane_f64(sum, kp_pair_lane_f64(x, y, KP_PAIR_MUL), KP_PAIR_ADD);
}

static inline __attribute__((always_inline)) float64x2_t kp_dot_pair(
        float64x2_t sum, float64x2_t x, float64x2_t y, int replay) {
#pragma clang fp contract(off)
    if (!replay) return vaddq_f64(sum, vmulq_f64(x, y));
    return (float64x2_t){kp_dot_step(sum[0], x[0], y[0], 1), kp_dot_step(sum[1], x[1], y[1], 1)};
}

static inline __attribute__((always_inline)) double kp_dot_fold(double a, double b, int replay) {
    return replay ? kp_pair_lane_f64(a, b, KP_PAIR_ADD) : a + b;
}

static inline __attribute__((always_inline)) double kp_dot_order(
        const double *x, int64_t n, const double *y, int replay) {
    float64x2_t a = vdupq_n_f64(0), b = a;
    int64_t i = 0;
    for (; i <= n - 4; i += 4) {
        a = kp_dot_pair(a, vld1q_f64(x + i), vld1q_f64(y + i), replay);
        b = kp_dot_pair(b, vld1q_f64(x + i + 2), vld1q_f64(y + i + 2), replay);
    }
    double lo = a[0];
    for (; i < n; ++i) lo = kp_dot_step(lo, x[i], y[i], replay);
    return kp_dot_fold(kp_dot_fold(a[1], b[1], replay), kp_dot_fold(lo, b[0], replay), replay);
}

/* Only dereference actual indices. Unsigned addition preserves decreasing
 * and zero steps. Callers prove start and end bounds before selection. */
static inline __attribute__((always_inline)) double kp_dot_stride(
        const double *x, const double *y, uintptr_t n, uintptr_t dx, uintptr_t dy,
        uintptr_t ix, uintptr_t iy, int replay) {
    float64x2_t sum = vdupq_n_f64(0);
    for (; n >= 2; n -= 2) {
        float64x2_t u = {x[ix + dx], x[ix]};
        float64x2_t v = {y[iy + dy], y[iy]};
        sum = kp_dot_pair(sum, u, v, replay);
        ix += 2 * dx;
        iy += 2 * dy;
    }
    double lo = sum[0];
    if (n) lo = kp_dot_step(lo, x[ix], y[iy], replay);
    return kp_dot_fold(sum[1], lo, replay);
}

#endif
