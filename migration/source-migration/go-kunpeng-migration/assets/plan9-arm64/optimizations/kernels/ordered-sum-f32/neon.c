/* SPDX-License-Identifier: MulanPSL-2.0 */
#include "fp-pair.h"

static inline __attribute__((always_inline)) float
kp_add_lane(float a, float b, int replay)
{
    return replay ? kp_pair_lane_f32(a, b, KP_PAIR_ADD) : a + b;
}

static inline __attribute__((always_inline)) float32x4_t
kp_add_block(float32x4_t a, float32x4_t b, int replay)
{
    if (!replay)
        return vaddq_f32(a, b);
    return (float32x4_t){kp_add_lane(a[0], b[0], 1), kp_add_lane(a[1], b[1], 1),
                         kp_add_lane(a[2], b[2], 1), kp_add_lane(a[3], b[3], 1)};
}

/* A tail of two enters between the two horizontal adds. Every add
 * contributes to the result. Only a non-finite result needs SSE replay. */
static inline __attribute__((always_inline)) float
kp_sum_order_f32(const float *x, int64_t n, int replay)
{
    float32x4_t a = {0}, b = {0}, c = {0}, d = {0};
    while (n && ((uintptr_t)x & 15)) {
        a[0] = kp_add_lane(a[0], *x++, replay);
        --n;
    }
    if (!n)
        return a[0];

#pragma clang loop unroll(disable)
    for (; n >= 16; x += 16, n -= 16) {
        a = kp_add_block(a, vld1q_f32(x), replay);
        b = kp_add_block(b, vld1q_f32(x + 4), replay);
        c = kp_add_block(c, vld1q_f32(x + 8), replay);
        d = kp_add_block(d, vld1q_f32(x + 12), replay);
    }
    a = kp_add_block(a, d, replay);
    b = kp_add_block(b, c, replay);
    if (n & 8) {
        a = kp_add_block(a, vld1q_f32(x), replay);
        b = kp_add_block(b, vld1q_f32(x + 4), replay);
        x += 8;
    }
    a = kp_add_block(a, b, replay);
    if (n & 4) {
        a = kp_add_block(a, vld1q_f32(x), replay);
        x += 4;
    }
    float32x2_t pair = replay
        ? (float32x2_t){kp_add_lane(a[0], a[1], 1), kp_add_lane(a[2], a[3], 1)}
        : vpadd_f32(vget_low_f32(a), vget_high_f32(a));
    if (n & 2) {
        pair[0] = kp_add_lane(pair[0], x[0], replay);
        pair[1] = kp_add_lane(pair[1], x[1], replay);
        x += 2;
    }
    float sum = kp_add_lane(pair[0], pair[1], replay);
    return n & 1 ? kp_add_lane(sum, *x, replay) : sum;
}

float kp_ordered_sum_f32(const float *x, int64_t n)
{
    float sum = kp_sum_order_f32(x, n, 0);
    if (__builtin_expect(!__builtin_isfinite(sum), 0))
        return kp_sum_order_f32(x, n, 1);
    return sum;
}
