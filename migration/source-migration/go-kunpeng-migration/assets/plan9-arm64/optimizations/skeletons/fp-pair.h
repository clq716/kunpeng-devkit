/* Two vector inputs. Both operands preserve their declared order, including NaN payloads.
 * Default IEEE rounding, gradual underflow, non-trapping FP, no fast-math or default NaN.
 * A snapshot group consumes both sources before writing any element in that group.
 * SPDX-License-Identifier: MulanPSL-2.0
 */
#ifndef KUNPENG_FP_PAIR_H
#define KUNPENG_FP_PAIR_H

#include <arm_neon.h>
#include "fp-map-order.h"

enum kp_pair_op { KP_PAIR_ADD, KP_PAIR_SUB, KP_PAIR_MUL, KP_PAIR_DIV };

static inline float kp_pair_lane_f32(float a, float b, enum kp_pair_op op) {
    kp_float32 r;
    if (op == KP_PAIR_ADD) r.value = a + b;
    else if (op == KP_PAIR_SUB) r.value = a - b;
    else if (op == KP_PAIR_MUL) r.value = a * b;
    else r.value = a / b;
    if ((r.bits << 1) > (0x7f800000u << 1)) {
        kp_float32 x = {.value = a}, y = {.value = b};
        uint32_t payload = (x.bits << 1) > (0x7f800000u << 1) ? x.bits :
                           (y.bits << 1) > (0x7f800000u << 1) ? y.bits : 0xffc00000u;
        r.bits = payload | 0x00400000u;
    }
    return r.value;
}

static inline float32x4_t kp_pair_vec_f32(const float *lhs, const float *rhs, enum kp_pair_op op) {
    float32x4_t a = vld1q_f32(lhs), b = vld1q_f32(rhs);
    if (op == KP_PAIR_ADD) return vaddq_f32(a, b);
    if (op == KP_PAIR_SUB) return vsubq_f32(a, b);
    if (op == KP_PAIR_MUL) return vmulq_f32(a, b);
    return vdivq_f32(a, b);
}

/* Apply the scalar lane's NaN choice before retaining a vector across the copy. */
static inline float32x4_t kp_pair_snapshot_f32(const float *lhs, const float *rhs, enum kp_pair_op op) {
    float32x4_t a = vld1q_f32(lhs), b = vld1q_f32(rhs);
    float32x4_t r = kp_pair_vec_f32(lhs, rhs, op);
    uint32x4_t fallback = vdupq_n_u32(0xffc00000u);
    uint32x4_t payload = vbslq_u32(vceqq_f32(b, b), fallback, vreinterpretq_u32_f32(b));
    payload = vbslq_u32(vceqq_f32(a, a), payload, vreinterpretq_u32_f32(a));
    payload = vorrq_u32(payload, vdupq_n_u32(0x00400000u));
    return vbslq_f32(vceqq_f32(r, r), r, vreinterpretq_f32_u32(payload));
}

static inline __attribute__((always_inline)) void kp_pair_f32(float *dst, const float *lhs, const float *rhs,
        int64_t n, int64_t prefix, const uint16_t *groups, unsigned count, float *scratch, enum kp_pair_op op) {
    uintptr_t bytes = (uintptr_t)n * sizeof(*dst);
    int64_t i = 0;
    if (!kp_snapshot_backward(dst, lhs, bytes) && !kp_snapshot_backward(dst, rhs, bytes)) {
        /* FMAX propagates NaNs. Never replace it with FMAXNM. Affected blocks
         * are replayed in the scalar path before any destination is changed. */
        for (; n - i >= 32; i += 32) {
            float32x4_t r0 = kp_pair_vec_f32(lhs + i, rhs + i, op);
            float32x4_t r1 = kp_pair_vec_f32(lhs + i + 4, rhs + i + 4, op);
            float32x4_t r2 = kp_pair_vec_f32(lhs + i + 8, rhs + i + 8, op);
            float32x4_t r3 = kp_pair_vec_f32(lhs + i + 12, rhs + i + 12, op);
            float32x4_t r4 = kp_pair_vec_f32(lhs + i + 16, rhs + i + 16, op);
            float32x4_t r5 = kp_pair_vec_f32(lhs + i + 20, rhs + i + 20, op);
            float32x4_t r6 = kp_pair_vec_f32(lhs + i + 24, rhs + i + 24, op);
            float32x4_t r7 = kp_pair_vec_f32(lhs + i + 28, rhs + i + 28, op);
            float32x4_t m0 = vmaxq_f32(vmaxq_f32(r0, r1), vmaxq_f32(r2, r3));
            float32x4_t m1 = vmaxq_f32(vmaxq_f32(r4, r5), vmaxq_f32(r6, r7));
            float high = vmaxvq_f32(vmaxq_f32(m0, m1));
            if (__builtin_expect(high != high, 0)) break;
            vst1q_f32(dst + i, r0);
            vst1q_f32(dst + i + 4, r1);
            vst1q_f32(dst + i + 8, r2);
            vst1q_f32(dst + i + 12, r3);
            vst1q_f32(dst + i + 16, r4);
            vst1q_f32(dst + i + 20, r5);
            vst1q_f32(dst + i + 24, r6);
            vst1q_f32(dst + i + 28, r7);
        }
        for (; n - i >= 8; i += 8) {
            float32x4_t r0 = kp_pair_vec_f32(lhs + i, rhs + i, op);
            float32x4_t r1 = kp_pair_vec_f32(lhs + i + 4, rhs + i + 4, op);
            float high = vmaxvq_f32(vmaxq_f32(r0, r1));
            if (__builtin_expect(high != high, 0)) break;
            vst1q_f32(dst + i, r0);
            vst1q_f32(dst + i + 4, r1);
        }
        for (; n - i >= 4; i += 4) {
            float32x4_t r0 = kp_pair_vec_f32(lhs + i, rhs + i, op);
            float high = vmaxvq_f32(r0);
            if (__builtin_expect(high != high, 0)) break;
            vst1q_f32(dst + i, r0);
        }
    } else {
        /* Mixed directions can make both forward and reverse traversal incorrect. */
        for (; i < prefix && i < n; ++i) dst[i] = kp_pair_lane_f32(lhs[i], rhs[i], op);
#pragma clang loop unroll(full)
        for (unsigned g = 0; g < count; ++g) {
            int64_t size = groups[g];
            if (!size) continue;
            while (n - i >= size) {
                /* Retain up to 64 bytes outside scratch, leaving room for spills in a leaf frame. */
                int64_t held = size >= 16 ? 16 : 0;
                float32x4_t end[4];
#pragma clang loop unroll(full)
                for (int j = 0; j < 4; ++j) {
                    int64_t k = i + size - held + 4 * j;
                    if (held) end[j] = kp_pair_snapshot_f32(lhs + k, rhs + k, op);
                }
#pragma clang loop vectorize(disable) interleave(disable) unroll(disable)
                for (int64_t j = 0; j < size - held; ++j)
                    scratch[j] = kp_pair_lane_f32(lhs[i + j], rhs[i + j], op);
#pragma clang loop vectorize(disable) interleave(disable) unroll(disable)
                for (int64_t j = 0; j < size - held; ++j) dst[i + j] = scratch[j];
#pragma clang loop unroll(full)
                for (int j = 0; j < 4; ++j)
                    if (held) vst1q_f32(dst + i + size - held + 4 * j, end[j]);
                i += size;
            }
        }
    }
    for (; i < n; ++i) dst[i] = kp_pair_lane_f32(lhs[i], rhs[i], op);
}

static inline double kp_pair_lane_f64(double a, double b, enum kp_pair_op op) {
    kp_float64 r;
    if (op == KP_PAIR_ADD) r.value = a + b;
    else if (op == KP_PAIR_SUB) r.value = a - b;
    else if (op == KP_PAIR_MUL) r.value = a * b;
    else r.value = a / b;
    if ((r.bits << 1) > (0x7ff0000000000000ull << 1)) {
        kp_float64 x = {.value = a}, y = {.value = b};
        uint64_t payload = (x.bits << 1) > (0x7ff0000000000000ull << 1) ? x.bits :
                           (y.bits << 1) > (0x7ff0000000000000ull << 1) ? y.bits : 0xfff8000000000000ull;
        r.bits = payload | 0x0008000000000000ull;
    }
    return r.value;
}

static inline float64x2_t kp_pair_vec_f64(const double *lhs, const double *rhs, enum kp_pair_op op) {
    float64x2_t a = vld1q_f64(lhs), b = vld1q_f64(rhs);
    if (op == KP_PAIR_ADD) return vaddq_f64(a, b);
    if (op == KP_PAIR_SUB) return vsubq_f64(a, b);
    if (op == KP_PAIR_MUL) return vmulq_f64(a, b);
    return vdivq_f64(a, b);
}

/* Apply the scalar lane's NaN choice before retaining a vector across the copy. */
static inline float64x2_t kp_pair_snapshot_f64(const double *lhs, const double *rhs, enum kp_pair_op op) {
    float64x2_t a = vld1q_f64(lhs), b = vld1q_f64(rhs);
    float64x2_t r = kp_pair_vec_f64(lhs, rhs, op);
    uint64x2_t fallback = vdupq_n_u64(0xfff8000000000000ull);
    uint64x2_t payload = vbslq_u64(vceqq_f64(b, b), fallback, vreinterpretq_u64_f64(b));
    payload = vbslq_u64(vceqq_f64(a, a), payload, vreinterpretq_u64_f64(a));
    payload = vorrq_u64(payload, vdupq_n_u64(0x0008000000000000ull));
    return vbslq_f64(vceqq_f64(r, r), r, vreinterpretq_f64_u64(payload));
}

static inline __attribute__((always_inline)) void kp_pair_f64(double *dst, const double *lhs, const double *rhs,
        int64_t n, int64_t prefix, const uint16_t *groups, unsigned count, double *scratch, enum kp_pair_op op) {
    uintptr_t bytes = (uintptr_t)n * sizeof(*dst);
    int64_t i = 0;
    if (!kp_snapshot_backward(dst, lhs, bytes) && !kp_snapshot_backward(dst, rhs, bytes)) {
        /* FMAX propagates NaNs. Never replace it with FMAXNM. Affected blocks
         * are replayed in the scalar path before any destination is changed. */
        for (; n - i >= 16; i += 16) {
            float64x2_t r0 = kp_pair_vec_f64(lhs + i, rhs + i, op);
            float64x2_t r1 = kp_pair_vec_f64(lhs + i + 2, rhs + i + 2, op);
            float64x2_t r2 = kp_pair_vec_f64(lhs + i + 4, rhs + i + 4, op);
            float64x2_t r3 = kp_pair_vec_f64(lhs + i + 6, rhs + i + 6, op);
            float64x2_t r4 = kp_pair_vec_f64(lhs + i + 8, rhs + i + 8, op);
            float64x2_t r5 = kp_pair_vec_f64(lhs + i + 10, rhs + i + 10, op);
            float64x2_t r6 = kp_pair_vec_f64(lhs + i + 12, rhs + i + 12, op);
            float64x2_t r7 = kp_pair_vec_f64(lhs + i + 14, rhs + i + 14, op);
            float64x2_t m0 = vmaxq_f64(vmaxq_f64(r0, r1), vmaxq_f64(r2, r3));
            float64x2_t m1 = vmaxq_f64(vmaxq_f64(r4, r5), vmaxq_f64(r6, r7));
            double high = vmaxvq_f64(vmaxq_f64(m0, m1));
            if (__builtin_expect(high != high, 0)) break;
            vst1q_f64(dst + i, r0);
            vst1q_f64(dst + i + 2, r1);
            vst1q_f64(dst + i + 4, r2);
            vst1q_f64(dst + i + 6, r3);
            vst1q_f64(dst + i + 8, r4);
            vst1q_f64(dst + i + 10, r5);
            vst1q_f64(dst + i + 12, r6);
            vst1q_f64(dst + i + 14, r7);
        }
        for (; n - i >= 4; i += 4) {
            float64x2_t r0 = kp_pair_vec_f64(lhs + i, rhs + i, op);
            float64x2_t r1 = kp_pair_vec_f64(lhs + i + 2, rhs + i + 2, op);
            double high = vmaxvq_f64(vmaxq_f64(r0, r1));
            if (__builtin_expect(high != high, 0)) break;
            vst1q_f64(dst + i, r0);
            vst1q_f64(dst + i + 2, r1);
        }
        for (; n - i >= 2; i += 2) {
            float64x2_t r0 = kp_pair_vec_f64(lhs + i, rhs + i, op);
            double high = vmaxvq_f64(r0);
            if (__builtin_expect(high != high, 0)) break;
            vst1q_f64(dst + i, r0);
        }
    } else {
        /* Mixed directions can make both forward and reverse traversal incorrect. */
        for (; i < prefix && i < n; ++i) dst[i] = kp_pair_lane_f64(lhs[i], rhs[i], op);
#pragma clang loop unroll(full)
        for (unsigned g = 0; g < count; ++g) {
            int64_t size = groups[g];
            if (!size) continue;
            while (n - i >= size) {
                /* Retain up to 64 bytes outside scratch, leaving room for spills in a leaf frame. */
                int64_t held = size >= 8 ? 8 : 0;
                float64x2_t end[4];
#pragma clang loop unroll(full)
                for (int j = 0; j < 4; ++j) {
                    int64_t k = i + size - held + 2 * j;
                    if (held) end[j] = kp_pair_snapshot_f64(lhs + k, rhs + k, op);
                }
#pragma clang loop vectorize(disable) interleave(disable) unroll(disable)
                for (int64_t j = 0; j < size - held; ++j)
                    scratch[j] = kp_pair_lane_f64(lhs[i + j], rhs[i + j], op);
#pragma clang loop vectorize(disable) interleave(disable) unroll(disable)
                for (int64_t j = 0; j < size - held; ++j) dst[i + j] = scratch[j];
#pragma clang loop unroll(full)
                for (int j = 0; j < 4; ++j)
                    if (held) vst1q_f64(dst + i + size - held + 2 * j, end[j]);
                i += size;
            }
        }
    }
    for (; i < n; ++i) dst[i] = kp_pair_lane_f64(lhs[i], rhs[i], op);
}

#endif
