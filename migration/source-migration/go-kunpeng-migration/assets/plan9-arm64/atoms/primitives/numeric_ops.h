/* Freestanding ARM64 numeric reduction, quantized dot-product & bitset micro-kernels.
 * Zero over-read past slice length (PROT_NONE guard-page safe).
 * SPDX-License-Identifier: MulanPSL-2.0
 */
#ifndef KUNPENG_NUMERIC_OPS_H
#define KUNPENG_NUMERIC_OPS_H

#include <stdint.h>
#if defined(__ARM_NEON)
#include <arm_neon.h>
#endif
#if defined(__ARM_FEATURE_SVE)
#include <arm_sve.h>
#endif

/* ---- Floating-point dot products (FP32 / FP64, 4-way FMA) ---- */
static inline float kp_dot_f32_scalar(const float *a, const float *b, int64_t n) {
    float acc = 0.0f;
    for (int64_t i = 0; i < n; i++) {
        acc += a[i] * b[i];
    }
    return acc;
}

#if defined(__ARM_NEON)
static inline float kp_dot_f32_neon(const float *a, const float *b, int64_t n) {
    int64_t i = 0;
    float32x4_t acc0 = vdupq_n_f32(0.0f);
    float32x4_t acc1 = vdupq_n_f32(0.0f);
    float32x4_t acc2 = vdupq_n_f32(0.0f);
    float32x4_t acc3 = vdupq_n_f32(0.0f);
    for (; i + 16 <= n; i += 16) {
        acc0 = vfmaq_f32(acc0, vld1q_f32(a + i), vld1q_f32(b + i));
        acc1 = vfmaq_f32(acc1, vld1q_f32(a + i + 4), vld1q_f32(b + i + 4));
        acc2 = vfmaq_f32(acc2, vld1q_f32(a + i + 8), vld1q_f32(b + i + 8));
        acc3 = vfmaq_f32(acc3, vld1q_f32(a + i + 12), vld1q_f32(b + i + 12));
    }
    acc0 = vaddq_f32(vaddq_f32(acc0, acc1), vaddq_f32(acc2, acc3));
    for (; i + 4 <= n; i += 4) {
        acc0 = vfmaq_f32(acc0, vld1q_f32(a + i), vld1q_f32(b + i));
    }
    float total = vaddvq_f32(acc0);
    for (; i < n; i++) {
        total += a[i] * b[i];
    }
    return total;
}
#endif

#if defined(__ARM_FEATURE_SVE)
static inline float kp_dot_f32_sve(const float *a, const float *b, int64_t n) {
    if (n <= 0) return 0.0f;
    uint64_t i = 0, un = (uint64_t)n;
    svfloat32_t acc = svdup_n_f32(0.0f);
    svbool_t pg = svwhilelt_b32(i, un);
    while (svptest_any(svptrue_b32(), pg)) {
        acc = svmla_f32_m(pg, acc, svld1_f32(pg, a + i), svld1_f32(pg, b + i));
        i += svcntw();
        pg = svwhilelt_b32(i, un);
    }
    return svaddv_f32(svptrue_b32(), acc);
}
#endif

static inline double kp_dot_f64_scalar(const double *a, const double *b, int64_t n) {
    double acc = 0.0;
    for (int64_t i = 0; i < n; i++) {
        acc += a[i] * b[i];
    }
    return acc;
}

#if defined(__ARM_NEON)
static inline double kp_dot_f64_neon(const double *a, const double *b, int64_t n) {
    int64_t i = 0;
    float64x2_t acc0 = vdupq_n_f64(0.0);
    float64x2_t acc1 = vdupq_n_f64(0.0);
    float64x2_t acc2 = vdupq_n_f64(0.0);
    float64x2_t acc3 = vdupq_n_f64(0.0);
    for (; i + 8 <= n; i += 8) {
        acc0 = vfmaq_f64(acc0, vld1q_f64(a + i), vld1q_f64(b + i));
        acc1 = vfmaq_f64(acc1, vld1q_f64(a + i + 2), vld1q_f64(b + i + 2));
        acc2 = vfmaq_f64(acc2, vld1q_f64(a + i + 4), vld1q_f64(b + i + 4));
        acc3 = vfmaq_f64(acc3, vld1q_f64(a + i + 6), vld1q_f64(b + i + 6));
    }
    acc0 = vaddq_f64(vaddq_f64(acc0, acc1), vaddq_f64(acc2, acc3));
    for (; i + 2 <= n; i += 2) {
        acc0 = vfmaq_f64(acc0, vld1q_f64(a + i), vld1q_f64(b + i));
    }
    double total = vaddvq_f64(acc0);
    for (; i < n; i++) {
        total += a[i] * b[i];
    }
    return total;
}
#endif

#if defined(__ARM_FEATURE_SVE)
static inline double kp_dot_f64_sve(const double *a, const double *b, int64_t n) {
    if (n <= 0) return 0.0;
    uint64_t i = 0, un = (uint64_t)n;
    svfloat64_t acc = svdup_n_f64(0.0);
    svbool_t pg = svwhilelt_b64(i, un);
    while (svptest_any(svptrue_b64(), pg)) {
        acc = svmla_f64_m(pg, acc, svld1_f64(pg, a + i), svld1_f64(pg, b + i));
        i += svcntd();
        pg = svwhilelt_b64(i, un);
    }
    return svaddv_f64(svptrue_b64(), acc);
}
#endif

/* ---- Squared L2 distance (FP32 / FP64) ---- */
static inline float kp_l2_sq_f32_scalar(const float *a, const float *b, int64_t n) {
    float acc = 0.0f;
    for (int64_t i = 0; i < n; i++) {
        float d = a[i] - b[i];
        acc += d * d;
    }
    return acc;
}

#if defined(__ARM_NEON)
static inline float kp_l2_sq_f32_neon(const float *a, const float *b, int64_t n) {
    int64_t i = 0;
    float32x4_t acc0 = vdupq_n_f32(0.0f);
    float32x4_t acc1 = vdupq_n_f32(0.0f);
    float32x4_t acc2 = vdupq_n_f32(0.0f);
    float32x4_t acc3 = vdupq_n_f32(0.0f);
    for (; i + 16 <= n; i += 16) {
        float32x4_t d0 = vsubq_f32(vld1q_f32(a + i), vld1q_f32(b + i));
        float32x4_t d1 = vsubq_f32(vld1q_f32(a + i + 4), vld1q_f32(b + i + 4));
        float32x4_t d2 = vsubq_f32(vld1q_f32(a + i + 8), vld1q_f32(b + i + 8));
        float32x4_t d3 = vsubq_f32(vld1q_f32(a + i + 12), vld1q_f32(b + i + 12));
        acc0 = vfmaq_f32(acc0, d0, d0);
        acc1 = vfmaq_f32(acc1, d1, d1);
        acc2 = vfmaq_f32(acc2, d2, d2);
        acc3 = vfmaq_f32(acc3, d3, d3);
    }
    acc0 = vaddq_f32(vaddq_f32(acc0, acc1), vaddq_f32(acc2, acc3));
    for (; i + 4 <= n; i += 4) {
        float32x4_t d = vsubq_f32(vld1q_f32(a + i), vld1q_f32(b + i));
        acc0 = vfmaq_f32(acc0, d, d);
    }
    float total = vaddvq_f32(acc0);
    for (; i < n; i++) {
        float d = a[i] - b[i];
        total += d * d;
    }
    return total;
}
#endif

#if defined(__ARM_FEATURE_SVE)
static inline float kp_l2_sq_f32_sve(const float *a, const float *b, int64_t n) {
    if (n <= 0) return 0.0f;
    uint64_t i = 0, un = (uint64_t)n;
    svfloat32_t acc = svdup_n_f32(0.0f);
    svbool_t pg = svwhilelt_b32(i, un);
    while (svptest_any(svptrue_b32(), pg)) {
        svfloat32_t d = svsub_f32_x(pg, svld1_f32(pg, a + i), svld1_f32(pg, b + i));
        acc = svmla_f32_m(pg, acc, d, d);
        i += svcntw();
        pg = svwhilelt_b32(i, un);
    }
    return svaddv_f32(svptrue_b32(), acc);
}
#endif

static inline double kp_l2_sq_f64_scalar(const double *a, const double *b, int64_t n) {
    double acc = 0.0;
    for (int64_t i = 0; i < n; i++) {
        double d = a[i] - b[i];
        acc += d * d;
    }
    return acc;
}

#if defined(__ARM_NEON)
static inline double kp_l2_sq_f64_neon(const double *a, const double *b, int64_t n) {
    int64_t i = 0;
    float64x2_t acc0 = vdupq_n_f64(0.0);
    float64x2_t acc1 = vdupq_n_f64(0.0);
    float64x2_t acc2 = vdupq_n_f64(0.0);
    float64x2_t acc3 = vdupq_n_f64(0.0);
    for (; i + 8 <= n; i += 8) {
        float64x2_t d0 = vsubq_f64(vld1q_f64(a + i), vld1q_f64(b + i));
        float64x2_t d1 = vsubq_f64(vld1q_f64(a + i + 2), vld1q_f64(b + i + 2));
        float64x2_t d2 = vsubq_f64(vld1q_f64(a + i + 4), vld1q_f64(b + i + 4));
        float64x2_t d3 = vsubq_f64(vld1q_f64(a + i + 6), vld1q_f64(b + i + 6));
        acc0 = vfmaq_f64(acc0, d0, d0);
        acc1 = vfmaq_f64(acc1, d1, d1);
        acc2 = vfmaq_f64(acc2, d2, d2);
        acc3 = vfmaq_f64(acc3, d3, d3);
    }
    acc0 = vaddq_f64(vaddq_f64(acc0, acc1), vaddq_f64(acc2, acc3));
    for (; i + 2 <= n; i += 2) {
        float64x2_t d = vsubq_f64(vld1q_f64(a + i), vld1q_f64(b + i));
        acc0 = vfmaq_f64(acc0, d, d);
    }
    double total = vaddvq_f64(acc0);
    for (; i < n; i++) {
        double d = a[i] - b[i];
        total += d * d;
    }
    return total;
}
#endif

#if defined(__ARM_FEATURE_SVE)
static inline double kp_l2_sq_f64_sve(const double *a, const double *b, int64_t n) {
    if (n <= 0) return 0.0;
    uint64_t i = 0, un = (uint64_t)n;
    svfloat64_t acc = svdup_n_f64(0.0);
    svbool_t pg = svwhilelt_b64(i, un);
    while (svptest_any(svptrue_b64(), pg)) {
        svfloat64_t d = svsub_f64_x(pg, svld1_f64(pg, a + i), svld1_f64(pg, b + i));
        acc = svmla_f64_m(pg, acc, d, d);
        i += svcntd();
        pg = svwhilelt_b64(i, un);
    }
    return svaddv_f64(svptrue_b64(), acc);
}
#endif

/* ---- Single-pass Cosine similarity components: out3[0]=dot, out3[1]=normA2, out3[2]=normB2 ---- */
static inline void kp_cosine_parts_f32_scalar(
    const float * __restrict__ a, const float * __restrict__ b, int64_t n, float * __restrict__ out3
) {
    float dot = 0.0f, na = 0.0f, nb = 0.0f;
    for (int64_t i = 0; i < n; i++) {
        float va = a[i], vb = b[i];
        dot += va * vb;
        na += va * va;
        nb += vb * vb;
    }
    out3[0] = dot;
    out3[1] = na;
    out3[2] = nb;
}

#if defined(__ARM_NEON)
static inline void kp_cosine_parts_f32_neon(
    const float * __restrict__ a, const float * __restrict__ b, int64_t n, float * __restrict__ out3
) {
    int64_t i = 0;
    float32x4_t d0 = vdupq_n_f32(0.0f), d1 = vdupq_n_f32(0.0f);
    float32x4_t a0 = vdupq_n_f32(0.0f), a1 = vdupq_n_f32(0.0f);
    float32x4_t b0 = vdupq_n_f32(0.0f), b1 = vdupq_n_f32(0.0f);
    for (; i + 8 <= n; i += 8) {
        float32x4_t va0 = vld1q_f32(a + i), vb0 = vld1q_f32(b + i);
        float32x4_t va1 = vld1q_f32(a + i + 4), vb1 = vld1q_f32(b + i + 4);
        d0 = vfmaq_f32(d0, va0, vb0);
        d1 = vfmaq_f32(d1, va1, vb1);
        a0 = vfmaq_f32(a0, va0, va0);
        a1 = vfmaq_f32(a1, va1, va1);
        b0 = vfmaq_f32(b0, vb0, vb0);
        b1 = vfmaq_f32(b1, vb1, vb1);
    }
    d0 = vaddq_f32(d0, d1);
    a0 = vaddq_f32(a0, a1);
    b0 = vaddq_f32(b0, b1);
    for (; i + 4 <= n; i += 4) {
        float32x4_t va = vld1q_f32(a + i), vb = vld1q_f32(b + i);
        d0 = vfmaq_f32(d0, va, vb);
        a0 = vfmaq_f32(a0, va, va);
        b0 = vfmaq_f32(b0, vb, vb);
    }
    float sdot = vaddvq_f32(d0), sna = vaddvq_f32(a0), snb = vaddvq_f32(b0);
    for (; i < n; i++) {
        float va = a[i], vb = b[i];
        sdot += va * vb;
        sna += va * va;
        snb += vb * vb;
    }
    out3[0] = sdot;
    out3[1] = sna;
    out3[2] = snb;
}
#endif

#if defined(__ARM_FEATURE_SVE)
static inline void kp_cosine_parts_f32_sve(
    const float * __restrict__ a, const float * __restrict__ b, int64_t n, float * __restrict__ out3
) {
    if (n <= 0) {
        out3[0] = 0.0f; out3[1] = 0.0f; out3[2] = 0.0f;
        return;
    }
    uint64_t i = 0, un = (uint64_t)n;
    svfloat32_t vd = svdup_n_f32(0.0f), vna = svdup_n_f32(0.0f), vnb = svdup_n_f32(0.0f);
    svbool_t pg = svwhilelt_b32(i, un);
    while (svptest_any(svptrue_b32(), pg)) {
        svfloat32_t va = svld1_f32(pg, a + i);
        svfloat32_t vb = svld1_f32(pg, b + i);
        vd = svmla_f32_m(pg, vd, va, vb);
        vna = svmla_f32_m(pg, vna, va, va);
        vnb = svmla_f32_m(pg, vnb, vb, vb);
        i += svcntw();
        pg = svwhilelt_b32(i, un);
    }
    out3[0] = svaddv_f32(svptrue_b32(), vd);
    out3[1] = svaddv_f32(svptrue_b32(), vna);
    out3[2] = svaddv_f32(svptrue_b32(), vnb);
}
#endif

/* ---- Element-wise FP32 add & u32 unsigned max reduction ---- */
static inline void kp_vadd_f32_scalar(float *dst, const float *a, const float *b, int64_t n) {
    for (int64_t i = 0; i < n; i++) {
        dst[i] = a[i] + b[i];
    }
}

#if defined(__ARM_NEON)
static inline void kp_vadd_f32_neon(float *dst, const float *a, const float *b, int64_t n) {
    int64_t i = 0;
    for (; i + 16 <= n; i += 16) {
        vst1q_f32(dst + i, vaddq_f32(vld1q_f32(a + i), vld1q_f32(b + i)));
        vst1q_f32(dst + i + 4, vaddq_f32(vld1q_f32(a + i + 4), vld1q_f32(b + i + 4)));
        vst1q_f32(dst + i + 8, vaddq_f32(vld1q_f32(a + i + 8), vld1q_f32(b + i + 8)));
        vst1q_f32(dst + i + 12, vaddq_f32(vld1q_f32(a + i + 12), vld1q_f32(b + i + 12)));
    }
    for (; i + 4 <= n; i += 4) {
        vst1q_f32(dst + i, vaddq_f32(vld1q_f32(a + i), vld1q_f32(b + i)));
    }
    for (; i < n; i++) {
        dst[i] = a[i] + b[i];
    }
}
#endif

#if defined(__ARM_FEATURE_SVE)
static inline void kp_vadd_f32_sve(float *dst, const float *a, const float *b, int64_t n) {
    if (n <= 0) return;
    uint64_t i = 0, un = (uint64_t)n;
    svbool_t pg = svwhilelt_b32(i, un);
    while (svptest_any(svptrue_b32(), pg)) {
        svst1_f32(pg, dst + i, svadd_f32_x(pg, svld1_f32(pg, a + i), svld1_f32(pg, b + i)));
        i += svcntw();
        pg = svwhilelt_b32(i, un);
    }
}
#endif

static inline uint32_t kp_max_u32_scalar(const uint32_t *a, int64_t n) {
    uint32_t m = 0;
    for (int64_t i = 0; i < n; i++) {
        if (a[i] > m) m = a[i];
    }
    return m;
}

#if defined(__ARM_NEON)
static inline uint32_t kp_max_u32_neon(const uint32_t *a, int64_t n) {
    int64_t i = 0;
    uint32x4_t m0 = vdupq_n_u32(0), m1 = vdupq_n_u32(0);
    for (; i + 8 <= n; i += 8) {
        m0 = vmaxq_u32(m0, vld1q_u32(a + i));
        m1 = vmaxq_u32(m1, vld1q_u32(a + i + 4));
    }
    m0 = vmaxq_u32(m0, m1);
    for (; i + 4 <= n; i += 4) {
        m0 = vmaxq_u32(m0, vld1q_u32(a + i));
    }
    uint32_t m = vmaxvq_u32(m0);
    for (; i < n; i++) {
        if (a[i] > m) m = a[i];
    }
    return m;
}
#endif

#if defined(__ARM_FEATURE_SVE)
static inline uint32_t kp_max_u32_sve(const uint32_t *a, int64_t n) {
    if (n <= 0) return 0u;
    uint64_t i = 0, un = (uint64_t)n;
    svuint32_t vmax = svdup_n_u32(0u);
    svbool_t pg = svwhilelt_b32(i, un);
    while (svptest_any(svptrue_b32(), pg)) {
        vmax = svmax_u32_m(pg, vmax, svld1_u32(pg, a + i));
        i += svcntw();
        pg = svwhilelt_b32(i, un);
    }
    return svmaxv_u32(svptrue_b32(), vmax);
}
#endif

/* ---- Quantized u8 / i8 dot products (NEON vmull+vpadalq & optional ASIMDDP vdotq) ---- */
static inline uint64_t kp_dot_u8_scalar(const uint8_t *a, const uint8_t *b, int64_t n) {
    uint64_t acc = 0;
    for (int64_t i = 0; i < n; i++) {
        acc += (uint64_t)a[i] * (uint64_t)b[i];
    }
    return acc;
}

#if defined(__ARM_NEON)
static inline uint64_t kp_dot_u8_neon(const uint8_t *a, const uint8_t *b, int64_t n) {
    int64_t i = 0;
    uint64_t total = 0;
    while (i + 16 <= n) {
        int64_t chunk_end = i + 16384;
        if (chunk_end > n) chunk_end = n;
        uint32x4_t acc0 = vdupq_n_u32(0), acc1 = vdupq_n_u32(0);
        for (; i + 16 <= chunk_end; i += 16) {
            uint8x16_t va = vld1q_u8(a + i);
            uint8x16_t vb = vld1q_u8(b + i);
            acc0 = vpadalq_u16(acc0, vmull_u8(vget_low_u8(va), vget_low_u8(vb)));
            acc1 = vpadalq_u16(acc1, vmull_high_u8(va, vb));
        }
        total += (uint64_t)vaddvq_u32(acc0) + (uint64_t)vaddvq_u32(acc1);
    }
    for (; i < n; i++) {
        total += (uint64_t)a[i] * (uint64_t)b[i];
    }
    return total;
}
#endif

#if defined(__ARM_FEATURE_DOTPROD)
static inline uint64_t kp_dot_u8_dotprod(const uint8_t *a, const uint8_t *b, int64_t n) {
    int64_t i = 0;
    uint64_t total = 0;
    while (i + 16 <= n) {
        int64_t chunk_end = i + 16384;
        if (chunk_end > n) chunk_end = n;
        uint32x4_t acc0 = vdupq_n_u32(0), acc1 = vdupq_n_u32(0);
        uint32x4_t acc2 = vdupq_n_u32(0), acc3 = vdupq_n_u32(0);
        for (; i + 64 <= chunk_end; i += 64) {
            acc0 = vdotq_u32(acc0, vld1q_u8(a + i), vld1q_u8(b + i));
            acc1 = vdotq_u32(acc1, vld1q_u8(a + i + 16), vld1q_u8(b + i + 16));
            acc2 = vdotq_u32(acc2, vld1q_u8(a + i + 32), vld1q_u8(b + i + 32));
            acc3 = vdotq_u32(acc3, vld1q_u8(a + i + 48), vld1q_u8(b + i + 48));
        }
        for (; i + 16 <= chunk_end; i += 16) {
            acc0 = vdotq_u32(acc0, vld1q_u8(a + i), vld1q_u8(b + i));
        }
        total += (uint64_t)vaddvq_u32(acc0) + (uint64_t)vaddvq_u32(acc1)
               + (uint64_t)vaddvq_u32(acc2) + (uint64_t)vaddvq_u32(acc3);
    }
    for (; i < n; i++) {
        total += (uint64_t)a[i] * (uint64_t)b[i];
    }
    return total;
}
#endif

static inline int64_t kp_dot_i8_scalar(const int8_t *a, const int8_t *b, int64_t n) {
    int64_t acc = 0;
    for (int64_t i = 0; i < n; i++) {
        acc += (int64_t)a[i] * (int64_t)b[i];
    }
    return acc;
}

#if defined(__ARM_NEON)
static inline int64_t kp_dot_i8_neon(const int8_t *a, const int8_t *b, int64_t n) {
    int64_t i = 0;
    int64_t total = 0;
    while (i + 16 <= n) {
        int64_t chunk_end = i + 16384;
        if (chunk_end > n) chunk_end = n;
        int32x4_t acc0 = vdupq_n_s32(0), acc1 = vdupq_n_s32(0);
        for (; i + 16 <= chunk_end; i += 16) {
            int8x16_t va = vld1q_s8(a + i);
            int8x16_t vb = vld1q_s8(b + i);
            acc0 = vpadalq_s16(acc0, vmull_s8(vget_low_s8(va), vget_low_s8(vb)));
            acc1 = vpadalq_s16(acc1, vmull_high_s8(va, vb));
        }
        total += (int64_t)vaddvq_s32(acc0) + (int64_t)vaddvq_s32(acc1);
    }
    for (; i < n; i++) {
        total += (int64_t)a[i] * (int64_t)b[i];
    }
    return total;
}
#endif

#if defined(__ARM_FEATURE_DOTPROD)
static inline int64_t kp_dot_i8_dotprod(const int8_t *a, const int8_t *b, int64_t n) {
    int64_t i = 0;
    int64_t total = 0;
    while (i + 16 <= n) {
        int64_t chunk_end = i + 16384;
        if (chunk_end > n) chunk_end = n;
        int32x4_t acc0 = vdupq_n_s32(0), acc1 = vdupq_n_s32(0);
        int32x4_t acc2 = vdupq_n_s32(0), acc3 = vdupq_n_s32(0);
        for (; i + 64 <= chunk_end; i += 64) {
            acc0 = vdotq_s32(acc0, vld1q_s8(a + i), vld1q_s8(b + i));
            acc1 = vdotq_s32(acc1, vld1q_s8(a + i + 16), vld1q_s8(b + i + 16));
            acc2 = vdotq_s32(acc2, vld1q_s8(a + i + 32), vld1q_s8(b + i + 32));
            acc3 = vdotq_s32(acc3, vld1q_s8(a + i + 48), vld1q_s8(b + i + 48));
        }
        for (; i + 16 <= chunk_end; i += 16) {
            acc0 = vdotq_s32(acc0, vld1q_s8(a + i), vld1q_s8(b + i));
        }
        total += (int64_t)vaddvq_s32(acc0) + (int64_t)vaddvq_s32(acc1)
               + (int64_t)vaddvq_s32(acc2) + (int64_t)vaddvq_s32(acc3);
    }
    for (; i < n; i++) {
        total += (int64_t)a[i] * (int64_t)b[i];
    }
    return total;
}
#endif

/* ---- Bitset operations (AND, OR, Hamming distance, fused AND+popcount) ---- */
static inline void kp_bytes_and_scalar(uint8_t *dst, const uint8_t *a, const uint8_t *b, int64_t n) {
    for (int64_t i = 0; i < n; i++) dst[i] = a[i] & b[i];
}

static inline void kp_bytes_or_scalar(uint8_t *dst, const uint8_t *a, const uint8_t *b, int64_t n) {
    for (int64_t i = 0; i < n; i++) dst[i] = a[i] | b[i];
}

#if defined(__ARM_NEON)
static inline void kp_bytes_and_neon(uint8_t *dst, const uint8_t *a, const uint8_t *b, int64_t n) {
    int64_t i = 0;
    for (; i + 64 <= n; i += 64) {
        vst1q_u8(dst + i, vandq_u8(vld1q_u8(a + i), vld1q_u8(b + i)));
        vst1q_u8(dst + i + 16, vandq_u8(vld1q_u8(a + i + 16), vld1q_u8(b + i + 16)));
        vst1q_u8(dst + i + 32, vandq_u8(vld1q_u8(a + i + 32), vld1q_u8(b + i + 32)));
        vst1q_u8(dst + i + 48, vandq_u8(vld1q_u8(a + i + 48), vld1q_u8(b + i + 48)));
    }
    for (; i + 16 <= n; i += 16) {
        vst1q_u8(dst + i, vandq_u8(vld1q_u8(a + i), vld1q_u8(b + i)));
    }
    for (; i < n; i++) dst[i] = a[i] & b[i];
}

static inline void kp_bytes_or_neon(uint8_t *dst, const uint8_t *a, const uint8_t *b, int64_t n) {
    int64_t i = 0;
    for (; i + 64 <= n; i += 64) {
        vst1q_u8(dst + i, vorrq_u8(vld1q_u8(a + i), vld1q_u8(b + i)));
        vst1q_u8(dst + i + 16, vorrq_u8(vld1q_u8(a + i + 16), vld1q_u8(b + i + 16)));
        vst1q_u8(dst + i + 32, vorrq_u8(vld1q_u8(a + i + 32), vld1q_u8(b + i + 32)));
        vst1q_u8(dst + i + 48, vorrq_u8(vld1q_u8(a + i + 48), vld1q_u8(b + i + 48)));
    }
    for (; i + 16 <= n; i += 16) {
        vst1q_u8(dst + i, vorrq_u8(vld1q_u8(a + i), vld1q_u8(b + i)));
    }
    for (; i < n; i++) dst[i] = a[i] | b[i];
}
#endif

#if defined(__ARM_FEATURE_SVE)
static inline void kp_bytes_and_sve(uint8_t *dst, const uint8_t *a, const uint8_t *b, int64_t n) {
    if (n <= 0) return;
    uint64_t i = 0, un = (uint64_t)n;
    svbool_t pg = svwhilelt_b8(i, un);
    while (svptest_any(svptrue_b8(), pg)) {
        svst1_u8(pg, dst + i, svand_u8_x(pg, svld1_u8(pg, a + i), svld1_u8(pg, b + i)));
        i += svcntb();
        pg = svwhilelt_b8(i, un);
    }
}

static inline void kp_bytes_or_sve(uint8_t *dst, const uint8_t *a, const uint8_t *b, int64_t n) {
    if (n <= 0) return;
    uint64_t i = 0, un = (uint64_t)n;
    svbool_t pg = svwhilelt_b8(i, un);
    while (svptest_any(svptrue_b8(), pg)) {
        svst1_u8(pg, dst + i, svorr_u8_x(pg, svld1_u8(pg, a + i), svld1_u8(pg, b + i)));
        i += svcntb();
        pg = svwhilelt_b8(i, un);
    }
}
#endif

static inline uint64_t kp_hamming_bytes_scalar(const uint8_t *a, const uint8_t *b, int64_t n) {
    uint64_t total = 0;
    int64_t i = 0;
    for (; i + 8 <= n; i += 8) {
        uint64_t va, vb;
        __builtin_memcpy(&va, a + i, 8);
        __builtin_memcpy(&vb, b + i, 8);
        total += (uint64_t)__builtin_popcountll(va ^ vb);
    }
    for (; i < n; i++) {
        total += (uint64_t)__builtin_popcount((unsigned)(a[i] ^ b[i]));
    }
    return total;
}

#if defined(__ARM_NEON)
static inline uint64_t kp_hamming_bytes_neon(const uint8_t *a, const uint8_t *b, int64_t n) {
    int64_t i = 0;
    uint64_t total = 0;
    while (i + 16 <= n) {
        uint8x16_t acc0 = vdupq_n_u8(0), acc1 = vdupq_n_u8(0);
        uint8x16_t acc2 = vdupq_n_u8(0), acc3 = vdupq_n_u8(0);
        int rounds = 0;
        while (i + 64 <= n && rounds < 31) {
            acc0 = vaddq_u8(acc0, vcntq_u8(veorq_u8(vld1q_u8(a + i), vld1q_u8(b + i))));
            acc1 = vaddq_u8(acc1, vcntq_u8(veorq_u8(vld1q_u8(a + i + 16), vld1q_u8(b + i + 16))));
            acc2 = vaddq_u8(acc2, vcntq_u8(veorq_u8(vld1q_u8(a + i + 32), vld1q_u8(b + i + 32))));
            acc3 = vaddq_u8(acc3, vcntq_u8(veorq_u8(vld1q_u8(a + i + 48), vld1q_u8(b + i + 48))));
            i += 64;
            rounds++;
        }
        while (i + 16 <= n && rounds < 31) {
            acc0 = vaddq_u8(acc0, vcntq_u8(veorq_u8(vld1q_u8(a + i), vld1q_u8(b + i))));
            i += 16;
            rounds++;
        }
        total += (uint64_t)vaddlvq_u8(acc0) + (uint64_t)vaddlvq_u8(acc1)
               + (uint64_t)vaddlvq_u8(acc2) + (uint64_t)vaddlvq_u8(acc3);
    }
    return total + kp_hamming_bytes_scalar(a + i, b + i, n - i);
}
#endif

#if defined(__ARM_FEATURE_SVE)
static inline uint64_t kp_hamming_bytes_sve(const uint8_t *a, const uint8_t *b, int64_t n) {
    if (n <= 0) return 0u;
    uint64_t i = 0, un = (uint64_t)n, total = 0;
    while (i < un) {
        svuint8_t acc = svdup_n_u8(0u);
        svbool_t pg = svwhilelt_b8(i, un);
        int rounds = 0;
        while (svptest_any(svptrue_b8(), pg) && rounds < 31) {
            svuint8_t x = sveor_u8_x(pg, svld1_u8(pg, a + i), svld1_u8(pg, b + i));
            acc = svadd_u8_m(pg, acc, svcnt_u8_z(pg, x));
            i += svcntb();
            pg = svwhilelt_b8(i, un);
            rounds++;
        }
        total += (uint64_t)svaddv_u8(svptrue_b8(), acc);
    }
    return total;
}
#endif

static inline uint64_t kp_bitset_and_popcount_scalar(const uint8_t *a, const uint8_t *b, int64_t n) {
    uint64_t total = 0;
    int64_t i = 0;
    for (; i + 8 <= n; i += 8) {
        uint64_t va, vb;
        __builtin_memcpy(&va, a + i, 8);
        __builtin_memcpy(&vb, b + i, 8);
        total += (uint64_t)__builtin_popcountll(va & vb);
    }
    for (; i < n; i++) {
        total += (uint64_t)__builtin_popcount((unsigned)(a[i] & b[i]));
    }
    return total;
}

#if defined(__ARM_NEON)
static inline uint64_t kp_bitset_and_popcount_neon(const uint8_t *a, const uint8_t *b, int64_t n) {
    int64_t i = 0;
    uint64_t total = 0;
    while (i + 16 <= n) {
        uint8x16_t acc0 = vdupq_n_u8(0), acc1 = vdupq_n_u8(0);
        uint8x16_t acc2 = vdupq_n_u8(0), acc3 = vdupq_n_u8(0);
        int rounds = 0;
        while (i + 64 <= n && rounds < 31) {
            acc0 = vaddq_u8(acc0, vcntq_u8(vandq_u8(vld1q_u8(a + i), vld1q_u8(b + i))));
            acc1 = vaddq_u8(acc1, vcntq_u8(vandq_u8(vld1q_u8(a + i + 16), vld1q_u8(b + i + 16))));
            acc2 = vaddq_u8(acc2, vcntq_u8(vandq_u8(vld1q_u8(a + i + 32), vld1q_u8(b + i + 32))));
            acc3 = vaddq_u8(acc3, vcntq_u8(vandq_u8(vld1q_u8(a + i + 48), vld1q_u8(b + i + 48))));
            i += 64;
            rounds++;
        }
        while (i + 16 <= n && rounds < 31) {
            acc0 = vaddq_u8(acc0, vcntq_u8(vandq_u8(vld1q_u8(a + i), vld1q_u8(b + i))));
            i += 16;
            rounds++;
        }
        total += (uint64_t)vaddlvq_u8(acc0) + (uint64_t)vaddlvq_u8(acc1)
               + (uint64_t)vaddlvq_u8(acc2) + (uint64_t)vaddlvq_u8(acc3);
    }
    return total + kp_bitset_and_popcount_scalar(a + i, b + i, n - i);
}
#endif

#if defined(__ARM_FEATURE_SVE)
static inline uint64_t kp_bitset_and_popcount_sve(const uint8_t *a, const uint8_t *b, int64_t n) {
    if (n <= 0) return 0u;
    uint64_t i = 0, un = (uint64_t)n, total = 0;
    while (i < un) {
        svuint8_t acc = svdup_n_u8(0u);
        svbool_t pg = svwhilelt_b8(i, un);
        int rounds = 0;
        while (svptest_any(svptrue_b8(), pg) && rounds < 31) {
            svuint8_t x = svand_u8_x(pg, svld1_u8(pg, a + i), svld1_u8(pg, b + i));
            acc = svadd_u8_m(pg, acc, svcnt_u8_z(pg, x));
            i += svcntb();
            pg = svwhilelt_b8(i, un);
            rounds++;
        }
        total += (uint64_t)svaddv_u8(svptrue_b8(), acc);
    }
    return total;
}
#endif

/* ---- In-place saturating int16 element-wise addition (sat_s16(a + b)) ---- */
static inline void kp_vsadd_i16_scalar(int16_t *dst, const int16_t *src, int64_t n) {
    for (int64_t i = 0; i < n; i++) {
        int32_t s = (int32_t)dst[i] + (int32_t)src[i];
        dst[i] = (int16_t)(s > 32767 ? 32767 : (s < -32768 ? -32768 : s));
    }
}

#if defined(__ARM_NEON)
static inline void kp_vsadd_i16_neon(int16_t *dst, const int16_t *src, int64_t n) {
    int64_t i = 0;
    for (; i + 16 <= n; i += 16) {
        vst1q_s16(dst + i,     vqaddq_s16(vld1q_s16(dst + i),     vld1q_s16(src + i)));
        vst1q_s16(dst + i + 8, vqaddq_s16(vld1q_s16(dst + i + 8), vld1q_s16(src + i + 8)));
    }
    for (; i + 8 <= n; i += 8) {
        vst1q_s16(dst + i, vqaddq_s16(vld1q_s16(dst + i), vld1q_s16(src + i)));
    }
    for (; i < n; i++) {
        int32_t s = (int32_t)dst[i] + (int32_t)src[i];
        dst[i] = (int16_t)(s > 32767 ? 32767 : (s < -32768 ? -32768 : s));
    }
}
#endif

#endif /* KUNPENG_NUMERIC_OPS_H */