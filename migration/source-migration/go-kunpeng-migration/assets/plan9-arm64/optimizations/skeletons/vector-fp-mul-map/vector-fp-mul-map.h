/* Element-wise scalar broadcast. The caller establishes 0 <= n <= len(dst).
 * Forward overlap follows a scalar loop in ascending index order.
 * SPDX-License-Identifier: MulanPSL-2.0
 */
#ifndef KUNPENG_FP_MUL_MAP_H
#define KUNPENG_FP_MUL_MAP_H

#include <stdint.h>
#include <arm_neon.h>

static inline void kp_mul_scalar_f32(float *dst, const float *src, int64_t n, float c) {
    int64_t i = 0;
    uintptr_t gap = (uintptr_t)dst - (uintptr_t)src;
    if (n >= 4 && (gap == 0 || gap >= (uintptr_t)n * sizeof(*src))) {
        float32x4_t k = vdupq_n_f32(c);
        for (; n - i >= 16; i += 16) {
            float32x4_t x0 = vld1q_f32(src + i);
            float32x4_t x1 = vld1q_f32(src + i + 4);
            float32x4_t x2 = vld1q_f32(src + i + 8);
            float32x4_t x3 = vld1q_f32(src + i + 12);
            vst1q_f32(dst + i, vmulq_f32(x0, k));
            vst1q_f32(dst + i + 4, vmulq_f32(x1, k));
            vst1q_f32(dst + i + 8, vmulq_f32(x2, k));
            vst1q_f32(dst + i + 12, vmulq_f32(x3, k));
        }
        if (n - i >= 8) {
            vst1q_f32(dst + i, vmulq_f32(vld1q_f32(src + i), k));
            vst1q_f32(dst + i + 4, vmulq_f32(vld1q_f32(src + i + 4), k));
            i += 8;
        }
        if (n - i >= 4) {
            vst1q_f32(dst + i, vmulq_f32(vld1q_f32(src + i), k));
            i += 4;
        }
    }
    for (; i < n; ++i) {
        dst[i] = src[i] * c;
    }
}

static inline void kp_mul_scalar_f64(double *dst, const double *src, int64_t n, double c) {
    int64_t i = 0;
    uintptr_t gap = (uintptr_t)dst - (uintptr_t)src;
    if (n >= 2 && (gap == 0 || gap >= (uintptr_t)n * sizeof(*src))) {
        float64x2_t k = vdupq_n_f64(c);
        for (; n - i >= 8; i += 8) {
            float64x2_t x0 = vld1q_f64(src + i);
            float64x2_t x1 = vld1q_f64(src + i + 2);
            float64x2_t x2 = vld1q_f64(src + i + 4);
            float64x2_t x3 = vld1q_f64(src + i + 6);
            vst1q_f64(dst + i, vmulq_f64(x0, k));
            vst1q_f64(dst + i + 2, vmulq_f64(x1, k));
            vst1q_f64(dst + i + 4, vmulq_f64(x2, k));
            vst1q_f64(dst + i + 6, vmulq_f64(x3, k));
        }
        if (n - i >= 4) {
            vst1q_f64(dst + i, vmulq_f64(vld1q_f64(src + i), k));
            vst1q_f64(dst + i + 2, vmulq_f64(vld1q_f64(src + i + 2), k));
            i += 4;
        }
        if (n - i >= 2) {
            vst1q_f64(dst + i, vmulq_f64(vld1q_f64(src + i), k));
            i += 2;
        }
    }
    for (; i < n; ++i) {
        dst[i] = src[i] * c;
    }
}

#include "../fp-map-order.h"

/* The caller supplies a verified sequence of snapshot sizes in elements. */
static inline void kp_mul_grouped_f32(float *dst, const float *src, int64_t n, float c,
        const uint16_t *groups, unsigned count, int constant_first, int tail_constant_first) {
    kp_float32 k = {.value = c};
    uint32_t magnitude = k.bits << 1;
    if (magnitude < (0x7f800000u << 1) && magnitude != 0) {
        if (n == 1) {
            dst[0] = src[0] * c;
            return;
        }
        if (!kp_snapshot_backward(dst, src, (uintptr_t)n * sizeof(*src))) {
            kp_mul_scalar_f32(dst, src, n, c);
            return;
        }
    }
    kp_grouped_f32(dst, src, n, c, groups, count, constant_first, tail_constant_first, 1);
}

/* The caller supplies a verified sequence of snapshot sizes in elements. */
/* A finite nonzero factor cannot produce an invalid product or override a source NaN. */
static inline int kp_mul_regular_f64(double c) {
    kp_float64 k = {.value = c};
    uint64_t magnitude = k.bits << 1;
    return magnitude < (0x7ff0000000000000ull << 1) && magnitude != 0;
}

static inline void kp_mul_grouped_f64(double *dst, const double *src, int64_t n, double c,
        const uint16_t *groups, unsigned count, int constant_first, int tail_constant_first) {
    if (kp_mul_regular_f64(c)) {
        if (n == 1) {
            dst[0] = src[0] * c;
            return;
        }
        if (!kp_snapshot_backward(dst, src, (uintptr_t)n * sizeof(*src))) {
            kp_mul_scalar_f64(dst, src, n, c);
            return;
        }
    }
    kp_grouped_f64(dst, src, n, c, groups, count, constant_first, tail_constant_first, 1);
}

#endif
