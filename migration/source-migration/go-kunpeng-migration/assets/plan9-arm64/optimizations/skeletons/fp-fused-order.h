/* 32 independent binary32 accumulators, then a separate scalar remainder.
 * Default IEEE rounding and gradual underflow. Fast math is not valid here.
 * SPDX-License-Identifier: MulanPSL-2.0
 */
#ifndef KUNPENG_FP_FUSED_ORDER_H
#define KUNPENG_FP_FUSED_ORDER_H

#include "fp-pair.h"

static inline float32x4_t kp_fused_block(float32x4_t acc, const float *x, const float *y, int square) {
    float32x4_t a = vld1q_f32(x), b = vld1q_f32(y);
    if (square) a = b = vsubq_f32(a, b);
    return vfmaq_f32(acc, a, b);
}

static inline __attribute__((always_inline)) float kp_fused_lane(float a, float b, float acc, int square) {
    if (square) a = b = kp_pair_lane_f32(a, b, KP_PAIR_SUB);
    float r = __builtin_fmaf(a, b, acc);
    if (!__builtin_isnan(r)) return r;
    /* The first multiplier wins, followed by the second and then the addend. */
    kp_float32 nan;
    nan.value = __builtin_isnan(a) ? a : __builtin_isnan(b) ? b : acc;
    nan.bits = __builtin_isnan(nan.value) ? nan.bits | 0x00400000u : 0xffc00000u;
    return nan.value;
}

static inline float kp_fused_add(float a, float b) {
    return kp_pair_lane_f32(a, b, KP_PAIR_ADD);
}

static inline float kp_fused_order(const float *x, int64_t n, const float *y, int square) {
    int64_t bulk = n & ~(int64_t)31;
    float tail = 0;
    for (int64_t j = bulk; j < n; ++j) {
        float u = x[j], v = y[j];
        if (square) u = v = u - v;
        tail = __builtin_fmaf(u, v, tail);
    }
    float r;
    if (bulk == 0) {
        /* Even an all-zero vector contributes +0: a negative tiny product
         * may have rounded down in magnitude to -0 in the last FMA. */
        r = tail + 0.0f;
    } else {
        float32x4_t z = vdupq_n_f32(0), a = z, ah = z, b = z, bh = z, c = z, ch = z, d = z, dh = z;
        for (int64_t j = 0; j < bulk; j += 32) {
            a  = kp_fused_block(a,  x + j,      y + j,      square);
            ah = kp_fused_block(ah, x + j + 4,  y + j + 4,  square);
            b  = kp_fused_block(b,  x + j + 8,  y + j + 8,  square);
            bh = kp_fused_block(bh, x + j + 12, y + j + 12, square);
            c  = kp_fused_block(c,  x + j + 16, y + j + 16, square);
            ch = kp_fused_block(ch, x + j + 20, y + j + 20, square);
            d  = kp_fused_block(d,  x + j + 24, y + j + 24, square);
            dh = kp_fused_block(dh, x + j + 28, y + j + 28, square);
        }
        float32x4_t lo = vaddq_f32(vaddq_f32(d, c), vaddq_f32(b, a));
        float32x4_t hi = vaddq_f32(vaddq_f32(dh, ch), vaddq_f32(bh, ah));
        float32x4_t sum = vaddq_f32(vsetq_lane_f32(tail, z, 0), vaddq_f32(hi, lo));
        r = vaddvq_f32(sum);
    }
    if (__builtin_expect(!__builtin_isnan(r), 1)) return r;

    /* All operations propagate NaNs. Only a NaN result needs payload replay. */
    tail = 0;
    for (int64_t j = bulk; j < n; ++j)
        tail = kp_fused_lane(x[j], y[j], tail, square);
    /* Visit columns in horizontal-reduction order. For a given output lane,
     * visit low A,B,C,D then high A,B,C,D. Only five partials are live. */
    float pair = 0, half = 0, low = 0, even = 0, first = 0;
    for (unsigned k = 0; k < 32; ++k) {
        unsigned column = (k >> 3) + (k & 4) + 8 * (k & 3);
        float q = 0;
        for (int64_t j = column; j < bulk; j += 32)
            q = kp_fused_lane(x[j], y[j], q, square);
        if (!(k & 1)) { pair = q; continue; }
        q = kp_fused_add(q, pair);
        if (!(k & 2)) { half = q; continue; }
        q = kp_fused_add(q, half);
        if (!(k & 4)) { low = q; continue; }
        q = kp_fused_add(k == 7 ? tail : 0, kp_fused_add(q, low));
        if (!(k & 8)) { even = q; continue; }
        q = kp_fused_add(even, q);
        if (!(k & 16)) first = q;
        else r = kp_fused_add(first, q);
    }
    return r;
}

#endif
