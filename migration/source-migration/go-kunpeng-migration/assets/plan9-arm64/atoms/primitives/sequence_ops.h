#ifndef KP_SEQUENCE_OPS_H
#define KP_SEQUENCE_OPS_H
/* Neighbour differences, running sums and byte planes.
 *
 * Integer arithmetic wraps, so the unsigned forms also serve signed data.
 * Differences and sums may run in place; partly overlapping buffers are not
 * supported. Byte planes need separate buffers. */
#include <stdint.h>
#if defined(__ARM_NEON)
#include <arm_neon.h>
#endif
#if defined(__ARM_FEATURE_SVE)
#include <arm_sve.h>
#endif

/* dst[i] = src[i] - src[i-1] with prev before the first element; returns the last source element. */
/* dst[i] = dst[i-1] + src[i] + bias with prev before the first element; returns the last output element. */
#define KP_DELTA_SCALAR(S, T)                                                                                         \
    static inline T kp_delta_encode_##S##_scalar(T *dst, const T *src, int64_t n, T prev) {                           \
        for (int64_t i = 0; i < n; i++) {                                                                             \
            T v = src[i];                                                                                             \
            dst[i] = (T)(v - prev);                                                                                   \
            prev = v;                                                                                                 \
        }                                                                                                             \
        return prev;                                                                                                  \
    }                                                                                                                 \
    static inline T kp_delta_decode_##S##_scalar(T *dst, const T *src, int64_t n, T bias, T prev) {                   \
        for (int64_t i = 0; i < n; i++) dst[i] = prev = (T)(prev + bias + src[i]);                                    \
        return prev;                                                                                                  \
    }
KP_DELTA_SCALAR(u32, uint32_t)
KP_DELTA_SCALAR(u64, uint64_t)

#if defined(__ARM_NEON)
#define KP_DELTA_ENCODE_NEON(S, T, VT, LANES)                                                                         \
    static inline T kp_delta_encode_##S##_neon(T *dst, const T *src, int64_t n, T prev) {                             \
        VT last = vdupq_n_##S(prev);                                                                                  \
        int64_t i = 0;                                                                                                \
        for (; i + 4 * LANES <= n; i += 4 * LANES) {                                                                  \
            VT v0 = vld1q_##S(src + i), v1 = vld1q_##S(src + i + LANES);                                              \
            VT v2 = vld1q_##S(src + i + 2 * LANES), v3 = vld1q_##S(src + i + 3 * LANES);                              \
            vst1q_##S(dst + i, vsubq_##S(v0, vextq_##S(last, v0, LANES - 1)));                                        \
            vst1q_##S(dst + i + LANES, vsubq_##S(v1, vextq_##S(v0, v1, LANES - 1)));                                  \
            vst1q_##S(dst + i + 2 * LANES, vsubq_##S(v2, vextq_##S(v1, v2, LANES - 1)));                              \
            vst1q_##S(dst + i + 3 * LANES, vsubq_##S(v3, vextq_##S(v2, v3, LANES - 1)));                              \
            last = v3;                                                                                                \
        }                                                                                                             \
        for (; i + LANES <= n; i += LANES) {                                                                          \
            VT v = vld1q_##S(src + i);                                                                                \
            vst1q_##S(dst + i, vsubq_##S(v, vextq_##S(last, v, LANES - 1)));                                          \
            last = v;                                                                                                 \
        }                                                                                                             \
        return kp_delta_encode_##S##_scalar(dst + i, src + i, n - i, vgetq_lane_##S(last, LANES - 1));                \
    }
KP_DELTA_ENCODE_NEON(u32, uint32_t, uint32x4_t, 4)
KP_DELTA_ENCODE_NEON(u64, uint64_t, uint64x2_t, 2)

static inline uint32_t kp_delta_decode_u32_neon(uint32_t *dst, const uint32_t *src, int64_t n, uint32_t bias, uint32_t prev) {
    const uint32x4_t zero = vdupq_n_u32(0);
    static const uint32_t steps[4] = {1, 2, 3, 4};
    const uint32x4_t ramp = vmulq_n_u32(vld1q_u32(steps), bias);
    const uint32x4_t group = vdupq_n_u32(4u * bias);
    uint32x4_t carry = vaddq_u32(vdupq_n_u32(prev), ramp);
    int64_t i = 0;
    for (; i + 8 <= n; i += 8) {
        uint32x4_t a = vld1q_u32(src + i), b = vld1q_u32(src + i + 4);
        a = vaddq_u32(a, vextq_u32(zero, a, 3));
        b = vaddq_u32(b, vextq_u32(zero, b, 3));
        a = vaddq_u32(a, vextq_u32(zero, a, 2));
        b = vaddq_u32(b, vextq_u32(zero, b, 2));
        /* the second group also takes the total of the first one, so only one addition is carried across iterations */
        b = vaddq_u32(b, vdupq_laneq_u32(a, 3));
        vst1q_u32(dst + i, vaddq_u32(a, carry));
        vst1q_u32(dst + i + 4, vaddq_u32(b, vaddq_u32(carry, group)));
        carry = vaddq_u32(vaddq_u32(carry, vaddq_u32(group, group)), vdupq_laneq_u32(b, 3));
    }
    return kp_delta_decode_u32_scalar(dst + i, src + i, n - i, bias, vgetq_lane_u32(carry, 0) - bias);
}

static inline uint64_t kp_delta_decode_u64_neon(uint64_t *dst, const uint64_t *src, int64_t n, uint64_t bias, uint64_t prev) {
    const uint64x2_t zero = vdupq_n_u64(0), group = vdupq_n_u64(2u * bias);
    uint64x2_t carry = vcombine_u64(vcreate_u64(prev + bias), vcreate_u64(prev + 2u * bias));
    int64_t i = 0;
    for (; i + 4 <= n; i += 4) {
        uint64x2_t a = vld1q_u64(src + i), b = vld1q_u64(src + i + 2);
        a = vaddq_u64(a, vextq_u64(zero, a, 1));
        b = vaddq_u64(vaddq_u64(b, vextq_u64(zero, b, 1)), vdupq_laneq_u64(a, 1));
        vst1q_u64(dst + i, vaddq_u64(a, carry));
        vst1q_u64(dst + i + 2, vaddq_u64(b, vaddq_u64(carry, group)));
        carry = vaddq_u64(vaddq_u64(carry, vaddq_u64(group, group)), vdupq_laneq_u64(b, 1));
    }
    return kp_delta_decode_u64_scalar(dst + i, src + i, n - i, bias, vgetq_lane_u64(carry, 0) - bias);
}
#endif

/* ---- Byte planes ----
 * split: byte b of element i goes to dst[b * n + i]; merge is the inverse. width is 2, 4 or 8 bytes per element.
 * The scalar loops also finish the vector versions, so they must not be widened: that spills far too much stack. */
static inline void kp_planes_split_scalar(uint8_t *dst, const uint8_t *src, int64_t n, int64_t width, int64_t from) {
#pragma clang loop vectorize(disable) interleave(disable)
    for (int64_t i = from; i < n; i++)
#pragma clang loop vectorize(disable) interleave(disable) unroll(disable)
        for (int64_t b = 0; b < width; b++) dst[b * n + i] = src[i * width + b];
}

static inline void kp_planes_merge_scalar(uint8_t *dst, const uint8_t *src, int64_t n, int64_t width, int64_t from) {
#pragma clang loop vectorize(disable) interleave(disable)
    for (int64_t i = from; i < n; i++)
#pragma clang loop vectorize(disable) interleave(disable) unroll(disable)
        for (int64_t b = 0; b < width; b++) dst[i * width + b] = src[b * n + i];
}

#if defined(__ARM_NEON)
static inline void kp_planes_split_neon(uint8_t *dst, const uint8_t *src, int64_t n, int64_t width) {
    int64_t i = 0;
    for (; i + 16 <= n; i += 16) {
        const uint8_t *p = src + i * width;
        uint8_t *q = dst + i;
        if (width == 2) {
            uint8x16x2_t v = vld2q_u8(p);
            vst1q_u8(q, v.val[0]);
            vst1q_u8(q + n, v.val[1]);
        } else if (width == 4) {
            uint8x16x4_t v = vld4q_u8(p);
            vst1q_u8(q, v.val[0]);
            vst1q_u8(q + n, v.val[1]);
            vst1q_u8(q + 2 * n, v.val[2]);
            vst1q_u8(q + 3 * n, v.val[3]);
        } else {
            uint8x16x4_t a = vld4q_u8(p), b = vld4q_u8(p + 64);
            vst1q_u8(q, vuzp1q_u8(a.val[0], b.val[0]));
            vst1q_u8(q + n, vuzp1q_u8(a.val[1], b.val[1]));
            vst1q_u8(q + 2 * n, vuzp1q_u8(a.val[2], b.val[2]));
            vst1q_u8(q + 3 * n, vuzp1q_u8(a.val[3], b.val[3]));
            vst1q_u8(q + 4 * n, vuzp2q_u8(a.val[0], b.val[0]));
            vst1q_u8(q + 5 * n, vuzp2q_u8(a.val[1], b.val[1]));
            vst1q_u8(q + 6 * n, vuzp2q_u8(a.val[2], b.val[2]));
            vst1q_u8(q + 7 * n, vuzp2q_u8(a.val[3], b.val[3]));
        }
    }
    kp_planes_split_scalar(dst, src, n, width, i);
}

static inline void kp_planes_merge_neon(uint8_t *dst, const uint8_t *src, int64_t n, int64_t width) {
    int64_t i = 0;
    for (; i + 16 <= n; i += 16) {
        const uint8_t *p = src + i;
        uint8_t *q = dst + i * width;
        if (width == 2) {
            uint8x16x2_t v = {{vld1q_u8(p), vld1q_u8(p + n)}};
            vst2q_u8(q, v);
        } else if (width == 4) {
            uint8x16x4_t v = {{vld1q_u8(p), vld1q_u8(p + n), vld1q_u8(p + 2 * n), vld1q_u8(p + 3 * n)}};
            vst4q_u8(q, v);
        } else {
            uint8x16_t v0 = vld1q_u8(p), v1 = vld1q_u8(p + n), v2 = vld1q_u8(p + 2 * n), v3 = vld1q_u8(p + 3 * n);
            uint8x16_t v4 = vld1q_u8(p + 4 * n), v5 = vld1q_u8(p + 5 * n), v6 = vld1q_u8(p + 6 * n), v7 = vld1q_u8(p + 7 * n);
            uint8x16x4_t a = {{vzip1q_u8(v0, v4), vzip1q_u8(v1, v5), vzip1q_u8(v2, v6), vzip1q_u8(v3, v7)}};
            uint8x16x4_t b = {{vzip2q_u8(v0, v4), vzip2q_u8(v1, v5), vzip2q_u8(v2, v6), vzip2q_u8(v3, v7)}};
            vst4q_u8(q, a);
            vst4q_u8(q + 64, b);
        }
    }
    kp_planes_merge_scalar(dst, src, n, width, i);
}
#endif

#endif /* KP_SEQUENCE_OPS_H */
