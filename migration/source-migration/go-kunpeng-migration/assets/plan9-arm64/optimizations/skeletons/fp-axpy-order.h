/* Separate multiply and add with SSE NaN precedence and ordered stores.
 * SPDX-License-Identifier: MulanPSL-2.0
 */
#ifndef KUNPENG_FP_AXPY_ORDER_H
#define KUNPENG_FP_AXPY_ORDER_H

#include "fp-pair.h"

static inline __attribute__((always_inline)) double kp_axpy_lane(double x, double factor, double y) {
#pragma clang fp contract(off)
    double product = kp_pair_lane_f64(x, factor, KP_PAIR_MUL);
    return kp_pair_lane_f64(product, y, KP_PAIR_ADD);
}

static inline float64x2_t kp_axpy_pair(const double *x, double factor, const double *y) {
#pragma clang fp contract(off)
    float64x2_t product = vmulq_n_f64(vld1q_f64(x), factor);
    return vaddq_f64(product, vld1q_f64(y));
}

/* On a NaN, recompute the group in source operand order before any store.
 * A NaN product always survives the subsequent addition. */
static inline __attribute__((always_inline)) void kp_axpy_group(
        double *dst, double factor, const double *x, const double *y, int width) {
    float64x2_t a = kp_axpy_pair(x, factor, y);
    if (width == 8) {
        float64x2_t b = kp_axpy_pair(x + 2, factor, y + 2);
        float64x2_t c = kp_axpy_pair(x + 4, factor, y + 4);
        float64x2_t d = kp_axpy_pair(x + 6, factor, y + 6);
        double high = vmaxvq_f64(vmaxq_f64(vmaxq_f64(a, b), vmaxq_f64(c, d)));
        if (high == high) {
            vst1q_f64(dst, a);
            vst1q_f64(dst + 2, b);
            vst1q_f64(dst + 4, c);
            vst1q_f64(dst + 6, d);
            return;
        }
    } else if (width == 4) {
        float64x2_t b = kp_axpy_pair(x + 2, factor, y + 2);
        double high = vmaxvq_f64(vmaxq_f64(a, b));
        if (high == high) {
            vst1q_f64(dst, a);
            vst1q_f64(dst + 2, b);
            return;
        }
    } else {
        double high = vmaxvq_f64(a);
        if (high == high) {
            vst1q_f64(dst, a);
            return;
        }
    }
    double values[8];
    for (int i = 0; i < width; ++i) values[i] = kp_axpy_lane(x[i], factor, y[i]);
    for (int i = 0; i < width; ++i) dst[i] = values[i];
}

static inline __attribute__((always_inline)) void kp_axpy_order(
        double *dst, double factor, const double *x, const double *y, int64_t n) {
    int64_t i = 0;
    if (n > 0 && ((uintptr_t)y & 15)) {
        dst[0] = kp_axpy_lane(x[0], factor, y[0]);
        i = 1;
    }
    for (; n - i >= 8; i += 8) kp_axpy_group(dst + i, factor, x + i, y + i, 8);
    for (; n - i >= 2; i += 2) kp_axpy_group(dst + i, factor, x + i, y + i, 2);
    if (i < n) dst[i] = kp_axpy_lane(x[i], factor, y[i]);
}

#endif
