/* Freestanding ARM64 quantized vector distance and low-bit dot-product primitives.
 * Zero over-read past slice length (PROT_NONE guard-page safe).
 * SPDX-License-Identifier: MulanPSL-2.0
 */
#ifndef KUNPENG_QUANT_OPS_H
#define KUNPENG_QUANT_OPS_H

#include <stdint.h>
#if defined(__ARM_NEON)
#include <arm_neon.h>
#endif
#if defined(__ARM_FEATURE_SVE)
#include <arm_sve.h>
#endif

#if defined(__ARM_NEON)
/* Four u8 * i8 products per lane. A product fits i16; widen before adding pairs.
 * The final unsigned add wraps modulo 2^32. No dot-product extension required. */
static inline uint32x4_t kp_dot_u8_i8_neon(uint32x4_t acc, uint8x16_t unsigned_bytes, int8x16_t signed_bytes) {
    int16x8_t lo = vmulq_s16(vreinterpretq_s16_u16(vmovl_u8(vget_low_u8(unsigned_bytes))),
                             vmovl_s8(vget_low_s8(signed_bytes)));
    int16x8_t hi = vmulq_s16(vreinterpretq_s16_u16(vmovl_high_u8(unsigned_bytes)),
                             vmovl_high_s8(signed_bytes));
    int32x4_t sums = vpaddq_s32(vpaddlq_s16(lo), vpaddlq_s16(hi));
    return vaddq_u32(acc, vreinterpretq_u32_s32(sums));
}

static inline uint32x4x2_t kp_dot_u8_i8_x2_neon(uint32x4x2_t acc, uint8x16x2_t unsigned_bytes, int8x16x2_t signed_bytes) {
    for (int i = 0; i < 2; ++i)
        acc.val[i] = kp_dot_u8_i8_neon(acc.val[i], unsigned_bytes.val[i], signed_bytes.val[i]);
    return acc;
}

static inline uint32x4x4_t kp_dot_u8_i8_x4_neon(uint32x4x4_t acc, uint8x16x4_t unsigned_bytes, int8x16x4_t signed_bytes) {
    for (int i = 0; i < 4; ++i)
        acc.val[i] = kp_dot_u8_i8_neon(acc.val[i], unsigned_bytes.val[i], signed_bytes.val[i]);
    return acc;
}
#endif

/* ---- Unsigned 8-bit squared L2 distance ---- */
static inline uint64_t kp_l2_sq_u8_scalar(const uint8_t *a, const uint8_t *b, int64_t n) {
    uint64_t acc = 0;
    for (int64_t i = 0; i < n; i++) {
        int32_t d = (int32_t)a[i] - (int32_t)b[i];
        acc += (uint64_t)(uint32_t)(d * d);
    }
    return acc;
}

#if defined(__ARM_NEON)
static inline uint64_t kp_l2_sq_u8_neon(const uint8_t *a, const uint8_t *b, int64_t n) {
    uint64_t total = 0;
    int64_t i = 0;
    while (i < n) {
        int64_t end = i + 65536;
        if (end > n) end = n;
        uint32x4_t acc0 = vdupq_n_u32(0);
        uint32x4_t acc1 = vdupq_n_u32(0);
        uint32x4_t acc2 = vdupq_n_u32(0);
        uint32x4_t acc3 = vdupq_n_u32(0);
        for (; i + 64 <= end; i += 64) {
            uint8x16_t d0 = vabdq_u8(vld1q_u8(a + i),      vld1q_u8(b + i));
            uint8x16_t d1 = vabdq_u8(vld1q_u8(a + i + 16), vld1q_u8(b + i + 16));
            uint8x16_t d2 = vabdq_u8(vld1q_u8(a + i + 32), vld1q_u8(b + i + 32));
            uint8x16_t d3 = vabdq_u8(vld1q_u8(a + i + 48), vld1q_u8(b + i + 48));
            acc0 = vpadalq_u16(acc0, vmull_u8(vget_low_u8(d0), vget_low_u8(d0)));
            acc0 = vpadalq_u16(acc0, vmull_high_u8(d0, d0));
            acc1 = vpadalq_u16(acc1, vmull_u8(vget_low_u8(d1), vget_low_u8(d1)));
            acc1 = vpadalq_u16(acc1, vmull_high_u8(d1, d1));
            acc2 = vpadalq_u16(acc2, vmull_u8(vget_low_u8(d2), vget_low_u8(d2)));
            acc2 = vpadalq_u16(acc2, vmull_high_u8(d2, d2));
            acc3 = vpadalq_u16(acc3, vmull_u8(vget_low_u8(d3), vget_low_u8(d3)));
            acc3 = vpadalq_u16(acc3, vmull_high_u8(d3, d3));
        }
        for (; i + 16 <= end; i += 16) {
            uint8x16_t d0 = vabdq_u8(vld1q_u8(a + i), vld1q_u8(b + i));
            acc0 = vpadalq_u16(acc0, vmull_u8(vget_low_u8(d0), vget_low_u8(d0)));
            acc0 = vpadalq_u16(acc0, vmull_high_u8(d0, d0));
        }
        total += vaddlvq_u32(acc0) + vaddlvq_u32(acc1) + vaddlvq_u32(acc2) + vaddlvq_u32(acc3);
        for (; i < end; i++) {
            int32_t d = (int32_t)a[i] - (int32_t)b[i];
            total += (uint64_t)(uint32_t)(d * d);
        }
    }
    return total;
}
#endif

#if defined(__ARM_FEATURE_DOTPROD)
static inline uint64_t kp_l2_sq_u8_dotprod(const uint8_t *a, const uint8_t *b, int64_t n) {
    uint64_t total = 0;
    int64_t i = 0;
    while (i < n) {
        int64_t end = i + 65536;
        if (end > n) end = n;
        uint32x4_t acc0 = vdupq_n_u32(0);
        uint32x4_t acc1 = vdupq_n_u32(0);
        uint32x4_t acc2 = vdupq_n_u32(0);
        uint32x4_t acc3 = vdupq_n_u32(0);
        for (; i + 64 <= end; i += 64) {
            uint8x16_t d0 = vabdq_u8(vld1q_u8(a + i),      vld1q_u8(b + i));
            uint8x16_t d1 = vabdq_u8(vld1q_u8(a + i + 16), vld1q_u8(b + i + 16));
            uint8x16_t d2 = vabdq_u8(vld1q_u8(a + i + 32), vld1q_u8(b + i + 32));
            uint8x16_t d3 = vabdq_u8(vld1q_u8(a + i + 48), vld1q_u8(b + i + 48));
            acc0 = vdotq_u32(acc0, d0, d0);
            acc1 = vdotq_u32(acc1, d1, d1);
            acc2 = vdotq_u32(acc2, d2, d2);
            acc3 = vdotq_u32(acc3, d3, d3);
        }
        for (; i + 16 <= end; i += 16) {
            uint8x16_t d0 = vabdq_u8(vld1q_u8(a + i), vld1q_u8(b + i));
            acc0 = vdotq_u32(acc0, d0, d0);
        }
        total += vaddlvq_u32(acc0) + vaddlvq_u32(acc1) + vaddlvq_u32(acc2) + vaddlvq_u32(acc3);
        for (; i < end; i++) {
            int32_t d = (int32_t)a[i] - (int32_t)b[i];
            total += (uint64_t)(uint32_t)(d * d);
        }
    }
    return total;
}
#endif

/* ---- Mixed FP32 x uint8 asymmetric dot product ---- */
static inline float kp_dot_f32_u8_scalar(const float *a, const uint8_t *b, int64_t n) {
    float acc = 0.0f;
    for (int64_t i = 0; i < n; i++) {
        acc += a[i] * (float)b[i];
    }
    return acc;
}

#if defined(__ARM_NEON)
static inline float kp_dot_f32_u8_neon(const float *a, const uint8_t *b, int64_t n) {
    float32x4_t acc0 = vdupq_n_f32(0.0f);
    float32x4_t acc1 = vdupq_n_f32(0.0f);
    float32x4_t acc2 = vdupq_n_f32(0.0f);
    float32x4_t acc3 = vdupq_n_f32(0.0f);
    int64_t i = 0;
    for (; i + 16 <= n; i += 16) {
        uint8x16_t vb = vld1q_u8(b + i);
        uint16x8_t lo16 = vmovl_u8(vget_low_u8(vb));
        uint16x8_t hi16 = vmovl_high_u8(vb);
        float32x4_t f0 = vcvtq_f32_u32(vmovl_u16(vget_low_u16(lo16)));
        float32x4_t f1 = vcvtq_f32_u32(vmovl_high_u16(lo16));
        float32x4_t f2 = vcvtq_f32_u32(vmovl_u16(vget_low_u16(hi16)));
        float32x4_t f3 = vcvtq_f32_u32(vmovl_high_u16(hi16));
        acc0 = vfmaq_f32(acc0, vld1q_f32(a + i),      f0);
        acc1 = vfmaq_f32(acc1, vld1q_f32(a + i + 4),  f1);
        acc2 = vfmaq_f32(acc2, vld1q_f32(a + i + 8),  f2);
        acc3 = vfmaq_f32(acc3, vld1q_f32(a + i + 12), f3);
    }
    acc0 = vaddq_f32(vaddq_f32(acc0, acc1), vaddq_f32(acc2, acc3));
    float total = vaddvq_f32(acc0);
    for (; i < n; i++) {
        total += a[i] * (float)b[i];
    }
    return total;
}
#endif

#if defined(__ARM_FEATURE_SVE)
static inline float kp_dot_f32_u8_sve(const float *a, const uint8_t *b, int64_t n) {
    svbool_t pt = svptrue_b32();
    int64_t vl = (int64_t)svcntw();
    svfloat32_t acc0 = svdup_f32(0.0f);
    svfloat32_t acc1 = svdup_f32(0.0f);
    int64_t i = 0;
    for (; i + 2 * vl <= n; i += 2 * vl) {
        svfloat32_t b0 = svcvt_f32_u32_x(pt, svld1ub_u32(pt, b + i));
        svfloat32_t b1 = svcvt_f32_u32_x(pt, svld1ub_u32(pt, b + i + vl));
        acc0 = svmla_f32_x(pt, acc0, svld1_f32(pt, a + i),      b0);
        acc1 = svmla_f32_x(pt, acc1, svld1_f32(pt, a + i + vl), b1);
    }
    acc0 = svadd_f32_x(pt, acc0, acc1);
    while (i < n) {
        svbool_t pg = svwhilelt_b32_s64(i, n);
        svfloat32_t fb = svcvt_f32_u32_x(pg, svld1ub_u32(pg, b + i));
        acc0 = svmla_f32_m(pg, acc0, svld1_f32(pg, a + i), fb);
        i += vl;
    }
    return svaddv_f32(pt, acc0);
}
#endif

/* ---- Unsigned 8-bit x split-plane packed 4-bit nibble dot product ----
 * packed[k] holds lo = packed[k] & 0x0F paired with q_lo[k]
 * and hi = packed[k] >> 4 paired with q_hi[k], for k in [0, half).
 */
static inline uint64_t kp_dot_u8_u4_scalar(const uint8_t *q_lo, const uint8_t *q_hi, const uint8_t *packed, int64_t half) {
    uint64_t acc = 0;
    for (int64_t i = 0; i < half; i++) {
        uint8_t p = packed[i];
        acc += (uint64_t)q_lo[i] * (uint64_t)(p & 0x0Fu);
        acc += (uint64_t)q_hi[i] * (uint64_t)(p >> 4);
    }
    return acc;
}

#if defined(__ARM_NEON)
static inline uint64_t kp_dot_u8_u4_neon(const uint8_t *q_lo, const uint8_t *q_hi, const uint8_t *packed, int64_t half) {
    uint8x16_t mask0f = vdupq_n_u8(0x0Fu);
    uint64_t total = 0;
    int64_t i = 0;
    while (i < half) {
        int64_t end = i + 65536;
        if (end > half) end = half;
        uint32x4_t acc0 = vdupq_n_u32(0);
        uint32x4_t acc1 = vdupq_n_u32(0);
        uint32x4_t acc2 = vdupq_n_u32(0);
        uint32x4_t acc3 = vdupq_n_u32(0);
        for (; i + 32 <= end; i += 32) {
            uint8x16_t p0 = vld1q_u8(packed + i);
            uint8x16_t p1 = vld1q_u8(packed + i + 16);
            uint8x16_t lo0 = vandq_u8(p0, mask0f);
            uint8x16_t lo1 = vandq_u8(p1, mask0f);
            uint8x16_t hi0 = vshrq_n_u8(p0, 4);
            uint8x16_t hi1 = vshrq_n_u8(p1, 4);
            uint8x16_t ql0 = vld1q_u8(q_lo + i);
            uint8x16_t ql1 = vld1q_u8(q_lo + i + 16);
            uint8x16_t qh0 = vld1q_u8(q_hi + i);
            uint8x16_t qh1 = vld1q_u8(q_hi + i + 16);
            acc0 = vpadalq_u16(acc0, vmull_u8(vget_low_u8(ql0), vget_low_u8(lo0)));
            acc0 = vpadalq_u16(acc0, vmull_high_u8(ql0, lo0));
            acc1 = vpadalq_u16(acc1, vmull_u8(vget_low_u8(ql1), vget_low_u8(lo1)));
            acc1 = vpadalq_u16(acc1, vmull_high_u8(ql1, lo1));
            acc2 = vpadalq_u16(acc2, vmull_u8(vget_low_u8(qh0), vget_low_u8(hi0)));
            acc2 = vpadalq_u16(acc2, vmull_high_u8(qh0, hi0));
            acc3 = vpadalq_u16(acc3, vmull_u8(vget_low_u8(qh1), vget_low_u8(hi1)));
            acc3 = vpadalq_u16(acc3, vmull_high_u8(qh1, hi1));
        }
        for (; i + 16 <= end; i += 16) {
            uint8x16_t p0 = vld1q_u8(packed + i);
            uint8x16_t lo0 = vandq_u8(p0, mask0f);
            uint8x16_t hi0 = vshrq_n_u8(p0, 4);
            uint8x16_t ql0 = vld1q_u8(q_lo + i);
            uint8x16_t qh0 = vld1q_u8(q_hi + i);
            acc0 = vpadalq_u16(acc0, vmull_u8(vget_low_u8(ql0), vget_low_u8(lo0)));
            acc0 = vpadalq_u16(acc0, vmull_high_u8(ql0, lo0));
            acc2 = vpadalq_u16(acc2, vmull_u8(vget_low_u8(qh0), vget_low_u8(hi0)));
            acc2 = vpadalq_u16(acc2, vmull_high_u8(qh0, hi0));
        }
        total += vaddlvq_u32(acc0) + vaddlvq_u32(acc1) + vaddlvq_u32(acc2) + vaddlvq_u32(acc3);
        for (; i < end; i++) {
            uint8_t p = packed[i];
            total += (uint64_t)q_lo[i] * (uint64_t)(p & 0x0Fu);
            total += (uint64_t)q_hi[i] * (uint64_t)(p >> 4);
        }
    }
    return total;
}
#endif

#if defined(__ARM_FEATURE_DOTPROD)
static inline uint64_t kp_dot_u8_u4_dotprod(const uint8_t *q_lo, const uint8_t *q_hi, const uint8_t *packed, int64_t half) {
    uint8x16_t mask0f = vdupq_n_u8(0x0Fu);
    uint64_t total = 0;
    int64_t i = 0;
    while (i < half) {
        int64_t end = i + 65536;
        if (end > half) end = half;
        uint32x4_t acc0 = vdupq_n_u32(0);
        uint32x4_t acc1 = vdupq_n_u32(0);
        uint32x4_t acc2 = vdupq_n_u32(0);
        uint32x4_t acc3 = vdupq_n_u32(0);
        for (; i + 32 <= end; i += 32) {
            uint8x16_t p0 = vld1q_u8(packed + i);
            uint8x16_t p1 = vld1q_u8(packed + i + 16);
            acc0 = vdotq_u32(acc0, vld1q_u8(q_lo + i),      vandq_u8(p0, mask0f));
            acc1 = vdotq_u32(acc1, vld1q_u8(q_lo + i + 16), vandq_u8(p1, mask0f));
            acc2 = vdotq_u32(acc2, vld1q_u8(q_hi + i),      vshrq_n_u8(p0, 4));
            acc3 = vdotq_u32(acc3, vld1q_u8(q_hi + i + 16), vshrq_n_u8(p1, 4));
        }
        for (; i + 16 <= end; i += 16) {
            uint8x16_t p0 = vld1q_u8(packed + i);
            acc0 = vdotq_u32(acc0, vld1q_u8(q_lo + i), vandq_u8(p0, mask0f));
            acc2 = vdotq_u32(acc2, vld1q_u8(q_hi + i), vshrq_n_u8(p0, 4));
        }
        total += vaddlvq_u32(acc0) + vaddlvq_u32(acc1) + vaddlvq_u32(acc2) + vaddlvq_u32(acc3);
        for (; i < end; i++) {
            uint8_t p = packed[i];
            total += (uint64_t)q_lo[i] * (uint64_t)(p & 0x0Fu);
            total += (uint64_t)q_hi[i] * (uint64_t)(p >> 4);
        }
    }
    return total;
}
#endif

/* ---- Packed 4-bit x 4-bit nibble dot product ---- */
static inline uint64_t kp_dot_u4_u4_scalar(const uint8_t *a, const uint8_t *b, int64_t n) {
    uint64_t acc = 0;
    for (int64_t i = 0; i < n; i++) {
        uint8_t va = a[i];
        uint8_t vb = b[i];
        acc += (uint64_t)(va & 0x0Fu) * (uint64_t)(vb & 0x0Fu);
        acc += (uint64_t)(va >> 4) * (uint64_t)(vb >> 4);
    }
    return acc;
}

#if defined(__ARM_NEON)
static inline uint64_t kp_dot_u4_u4_neon(const uint8_t *a, const uint8_t *b, int64_t n) {
    uint8x16_t mask0f = vdupq_n_u8(0x0Fu);
    uint64_t total = 0;
    int64_t i = 0;
    while (i < n) {
        int64_t end = i + 65536;
        if (end > n) end = n;
        uint32x4_t acc0 = vdupq_n_u32(0);
        uint32x4_t acc1 = vdupq_n_u32(0);
        uint32x4_t acc2 = vdupq_n_u32(0);
        uint32x4_t acc3 = vdupq_n_u32(0);
        for (; i + 32 <= end; i += 32) {
            uint8x16_t a0 = vld1q_u8(a + i);
            uint8x16_t a1 = vld1q_u8(a + i + 16);
            uint8x16_t b0 = vld1q_u8(b + i);
            uint8x16_t b1 = vld1q_u8(b + i + 16);
            uint8x16_t al0 = vandq_u8(a0, mask0f), bl0 = vandq_u8(b0, mask0f);
            uint8x16_t al1 = vandq_u8(a1, mask0f), bl1 = vandq_u8(b1, mask0f);
            uint8x16_t ah0 = vshrq_n_u8(a0, 4),    bh0 = vshrq_n_u8(b0, 4);
            uint8x16_t ah1 = vshrq_n_u8(a1, 4),    bh1 = vshrq_n_u8(b1, 4);
            acc0 = vpadalq_u16(acc0, vmull_u8(vget_low_u8(al0), vget_low_u8(bl0)));
            acc0 = vpadalq_u16(acc0, vmull_high_u8(al0, bl0));
            acc1 = vpadalq_u16(acc1, vmull_u8(vget_low_u8(al1), vget_low_u8(bl1)));
            acc1 = vpadalq_u16(acc1, vmull_high_u8(al1, bl1));
            acc2 = vpadalq_u16(acc2, vmull_u8(vget_low_u8(ah0), vget_low_u8(bh0)));
            acc2 = vpadalq_u16(acc2, vmull_high_u8(ah0, bh0));
            acc3 = vpadalq_u16(acc3, vmull_u8(vget_low_u8(ah1), vget_low_u8(bh1)));
            acc3 = vpadalq_u16(acc3, vmull_high_u8(ah1, bh1));
        }
        for (; i + 16 <= end; i += 16) {
            uint8x16_t a0 = vld1q_u8(a + i);
            uint8x16_t b0 = vld1q_u8(b + i);
            uint8x16_t al0 = vandq_u8(a0, mask0f), bl0 = vandq_u8(b0, mask0f);
            uint8x16_t ah0 = vshrq_n_u8(a0, 4),    bh0 = vshrq_n_u8(b0, 4);
            acc0 = vpadalq_u16(acc0, vmull_u8(vget_low_u8(al0), vget_low_u8(bl0)));
            acc0 = vpadalq_u16(acc0, vmull_high_u8(al0, bl0));
            acc2 = vpadalq_u16(acc2, vmull_u8(vget_low_u8(ah0), vget_low_u8(bh0)));
            acc2 = vpadalq_u16(acc2, vmull_high_u8(ah0, bh0));
        }
        total += vaddlvq_u32(acc0) + vaddlvq_u32(acc1) + vaddlvq_u32(acc2) + vaddlvq_u32(acc3);
        for (; i < end; i++) {
            uint8_t va = a[i];
            uint8_t vb = b[i];
            total += (uint64_t)(va & 0x0Fu) * (uint64_t)(vb & 0x0Fu);
            total += (uint64_t)(va >> 4) * (uint64_t)(vb >> 4);
        }
    }
    return total;
}
#endif

#if defined(__ARM_FEATURE_DOTPROD)
static inline uint64_t kp_dot_u4_u4_dotprod(const uint8_t *a, const uint8_t *b, int64_t n) {
    uint8x16_t mask0f = vdupq_n_u8(0x0Fu);
    uint64_t total = 0;
    int64_t i = 0;
    while (i < n) {
        int64_t end = i + 65536;
        if (end > n) end = n;
        uint32x4_t acc0 = vdupq_n_u32(0);
        uint32x4_t acc1 = vdupq_n_u32(0);
        uint32x4_t acc2 = vdupq_n_u32(0);
        uint32x4_t acc3 = vdupq_n_u32(0);
        for (; i + 32 <= end; i += 32) {
            uint8x16_t a0 = vld1q_u8(a + i);
            uint8x16_t a1 = vld1q_u8(a + i + 16);
            uint8x16_t b0 = vld1q_u8(b + i);
            uint8x16_t b1 = vld1q_u8(b + i + 16);
            acc0 = vdotq_u32(acc0, vandq_u8(a0, mask0f), vandq_u8(b0, mask0f));
            acc1 = vdotq_u32(acc1, vandq_u8(a1, mask0f), vandq_u8(b1, mask0f));
            acc2 = vdotq_u32(acc2, vshrq_n_u8(a0, 4),    vshrq_n_u8(b0, 4));
            acc3 = vdotq_u32(acc3, vshrq_n_u8(a1, 4),    vshrq_n_u8(b1, 4));
        }
        for (; i + 16 <= end; i += 16) {
            uint8x16_t a0 = vld1q_u8(a + i);
            uint8x16_t b0 = vld1q_u8(b + i);
            acc0 = vdotq_u32(acc0, vandq_u8(a0, mask0f), vandq_u8(b0, mask0f));
            acc2 = vdotq_u32(acc2, vshrq_n_u8(a0, 4),    vshrq_n_u8(b0, 4));
        }
        total += vaddlvq_u32(acc0) + vaddlvq_u32(acc1) + vaddlvq_u32(acc2) + vaddlvq_u32(acc3);
        for (; i < end; i++) {
            uint8_t va = a[i];
            uint8_t vb = b[i];
            total += (uint64_t)(va & 0x0Fu) * (uint64_t)(vb & 0x0Fu);
            total += (uint64_t)(va >> 4) * (uint64_t)(vb >> 4);
        }
    }
    return total;
}
#endif

#endif /* KUNPENG_QUANT_OPS_H */
