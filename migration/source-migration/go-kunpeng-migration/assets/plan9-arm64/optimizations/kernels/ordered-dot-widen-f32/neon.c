/* SPDX-License-Identifier: MulanPSL-2.0 */
#include "fp-dot-order.h"

/* Widen before multiplying. IEEE conversion quiets signaling NaNs while
 * preserving their sign and high payload bits (default FP environment). */
static inline __attribute__((always_inline)) float64x2_t
kp_wide_group(float64x2_t sum, const float *x, const float *y, int replay) {
    return kp_dot_pair(sum, vcvt_f64_f32(vld1_f32(x)), vcvt_f64_f32(vld1_f32(y)), replay);
}

static inline __attribute__((always_inline)) double
kp_wide_order(const float *x, const float *y, int64_t n, int replay) {
    float64x2_t a = {0}, b = {0};
    while (n && ((uintptr_t)y & 15)) {
        a[0] = kp_dot_step(a[0], *x++, *y++, replay);
        --n;
    }
    if (n >= 8) {
#pragma clang loop unroll(disable)
        do {
            a = kp_wide_group(a, x, y, replay);
            b = kp_wide_group(b, x + 2, y + 2, replay);
            a = kp_wide_group(a, x + 4, y + 4, replay);
            b = kp_wide_group(b, x + 6, y + 6, replay);
            x += 8; y += 8; n -= 8;
        } while (n >= 8);
        a = (float64x2_t){kp_dot_fold(a[0], b[0], replay), kp_dot_fold(a[1], b[1], replay)};
    }
    for (; n >= 2; x += 2, y += 2, n -= 2)
        a = kp_wide_group(a, x, y, replay);
    if (n) a[0] = kp_dot_step(a[0], x[0], y[0], replay);
    return kp_dot_fold(a[0], a[1], replay);
}

double kp_ordered_dot_widen_f32(const float *x, int64_t nx, const float *y, int64_t ny) {
    int64_t n = nx < ny ? nx : ny;
    double r = kp_wide_order(x, y, n, 0);
    if (__builtin_expect(__builtin_isnan(r), 0))
        return kp_wide_order(x, y, n, 1);
    return r;
}
