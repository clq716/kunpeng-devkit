/* Parameterized FP32/FP64 vector reduction, L2 distance, single-pass Cosine & micro-GEMV skeleton.
 * SPDX-License-Identifier: MulanPSL-2.0
 */
#ifndef KUNPENG_TEMPLATE_SIMD_FP_REDUCTION_H
#define KUNPENG_TEMPLATE_SIMD_FP_REDUCTION_H

#include <stdint.h>
#include "numeric_ops.h"

/* 4-row micro-GEMV: out4[0..3] += A_rows[0..3] dot x[0..n), reusing x across 4 rows. */
static inline void kp_gemv4_f32(
    float * __restrict__ out4,
    const float * __restrict__ r0,
    const float * __restrict__ r1,
    const float * __restrict__ r2,
    const float * __restrict__ r3,
    const float * __restrict__ x,
    int64_t n
) {
#if defined(__ARM_NEON)
    int64_t i = 0;
    float32x4_t a0 = vdupq_n_f32(0.0f), a1 = vdupq_n_f32(0.0f);
    float32x4_t a2 = vdupq_n_f32(0.0f), a3 = vdupq_n_f32(0.0f);
    for (; i + 4 <= n; i += 4) {
        float32x4_t vx = vld1q_f32(x + i);
        a0 = vfmaq_f32(a0, vld1q_f32(r0 + i), vx);
        a1 = vfmaq_f32(a1, vld1q_f32(r1 + i), vx);
        a2 = vfmaq_f32(a2, vld1q_f32(r2 + i), vx);
        a3 = vfmaq_f32(a3, vld1q_f32(r3 + i), vx);
    }
    float s0 = vaddvq_f32(a0), s1 = vaddvq_f32(a1), s2 = vaddvq_f32(a2), s3 = vaddvq_f32(a3);
    for (; i < n; i++) {
        float xi = x[i];
        s0 += r0[i] * xi;
        s1 += r1[i] * xi;
        s2 += r2[i] * xi;
        s3 += r3[i] * xi;
    }
    out4[0] = s0; out4[1] = s1; out4[2] = s2; out4[3] = s3;
#else
    out4[0] = kp_dot_f32_scalar(r0, x, n);
    out4[1] = kp_dot_f32_scalar(r1, x, n);
    out4[2] = kp_dot_f32_scalar(r2, x, n);
    out4[3] = kp_dot_f32_scalar(r3, x, n);
#endif
}

static inline float kp_dot_f32_auto(const float *a, const float *b, int64_t n) {
#if defined(__ARM_FEATURE_SVE)
    return kp_dot_f32_sve(a, b, n);
#elif defined(__ARM_NEON)
    return kp_dot_f32_neon(a, b, n);
#else
    return kp_dot_f32_scalar(a, b, n);
#endif
}

static inline double kp_l2_sq_f64_auto(const double *a, const double *b, int64_t n) {
#if defined(__ARM_FEATURE_SVE)
    return kp_l2_sq_f64_sve(a, b, n);
#elif defined(__ARM_NEON)
    return kp_l2_sq_f64_neon(a, b, n);
#else
    return kp_l2_sq_f64_scalar(a, b, n);
#endif
}

static inline void kp_cosine_parts_f32_auto(
    const float * __restrict__ a, const float * __restrict__ b, int64_t n, float * __restrict__ out3
) {
#if defined(__ARM_FEATURE_SVE)
    kp_cosine_parts_f32_sve(a, b, n, out3);
#elif defined(__ARM_NEON)
    kp_cosine_parts_f32_neon(a, b, n, out3);
#else
    kp_cosine_parts_f32_scalar(a, b, n, out3);
#endif
}

#endif /* KUNPENG_TEMPLATE_SIMD_FP_REDUCTION_H */
