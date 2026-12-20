/* SPDX-License-Identifier: MulanPSL-2.0 */
#include "fp-pair.h"

static inline __attribute__((always_inline)) float
kp_dot32_add(float a, float b, int replay) {
    return replay ? kp_pair_lane_f32(a, b, KP_PAIR_ADD) : a + b;
}

static inline __attribute__((always_inline)) float
kp_dot32_step(float sum, float x, float y, int replay) {
#pragma clang fp contract(off)
    if (!replay) return sum + x * y;
    return kp_dot32_add(sum, kp_pair_lane_f32(x, y, KP_PAIR_MUL), 1);
}

static inline __attribute__((always_inline)) float32x4_t
kp_dot32_group(float32x4_t sum, const float *x, const float *y, int replay) {
#pragma clang fp contract(off)
    if (!replay) return vaddq_f32(sum, vmulq_f32(vld1q_f32(x), vld1q_f32(y)));
    for (int j = 0; j < 4; ++j)
        sum[j] = kp_dot32_step(sum[j], x[j], y[j], 1);
    return sum;
}

static inline __attribute__((always_inline)) float
kp_dot32_order(const float *x, const float *y, int64_t n, int replay) {
    float32x4_t a = {0}, b = {0};
    while (n && ((uintptr_t)y & 15)) {
        a[0] = kp_dot32_step(a[0], *x++, *y++, replay);
        --n;
    }
    if (n >= 16) {
#pragma clang loop unroll(disable)
        do {
            a = kp_dot32_group(a, x, y, replay);
            b = kp_dot32_group(b, x + 4, y + 4, replay);
            a = kp_dot32_group(a, x + 8, y + 8, replay);
            b = kp_dot32_group(b, x + 12, y + 12, replay);
            x += 16; y += 16; n -= 16;
        } while (n >= 16);
        if (!replay) a = vaddq_f32(a, b);
        else for (int j = 0; j < 4; ++j) a[j] = kp_dot32_add(a[j], b[j], 1);
    }
    for (; n >= 4; x += 4, y += 4, n -= 4)
        a = kp_dot32_group(a, x, y, replay);
    for (; n; --n)
        a[0] = kp_dot32_step(a[0], *x++, *y++, replay);
    if (!replay) {
        float32x2_t t = vpadd_f32(vget_low_f32(a), vget_high_f32(a));
        return vpadds_f32(t);
    }
    return kp_dot32_add(kp_dot32_add(a[0], a[1], 1), kp_dot32_add(a[2], a[3], 1), 1);
}

float kp_ordered_dot_f32(const float *x, int64_t nx, const float *y, int64_t ny) {
    int64_t n = nx < ny ? nx : ny;
    float r = kp_dot32_order(x, y, n, 0);
    /* Every partial sum contributes. Only NaN needs operand-order repair. */
    if (__builtin_expect(__builtin_isnan(r), 0))
        return kp_dot32_order(x, y, n, 1);
    return r;
}
