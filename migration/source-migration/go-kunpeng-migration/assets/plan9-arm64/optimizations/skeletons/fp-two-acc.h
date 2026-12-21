/* Two alternating source vectors. KP_BITS, KP_DOT, KP_WIDE are compile-time
 * parameters, one specialization per translation unit. Compile with strict_fp.
 * SPDX-License-Identifier: MulanPSL-2.0
 */
#ifndef KUNPENG_FP_TWO_ACC_H
#define KUNPENG_FP_TWO_ACC_H

#if KP_BITS == 32 && KP_WIDE && KP_DOT
#include "fp-fused-order.h"
#else
#include "fp-pair.h"
#endif

#if KP_BITS == 32
typedef float kp_real;
typedef float32x4_t kp_quad;
#define KP_LOAD vld1q_f32
#define KP_FMA vfmaq_f32
#define KP_PAIR kp_pair_lane_f32
#elif KP_BITS == 64
typedef double kp_real;
typedef float64x2_t kp_quad;
#define KP_LOAD vld1q_f64
#define KP_FMA vfmaq_f64
#define KP_PAIR kp_pair_lane_f64
#else
#error Invalid element width
#endif

enum { HALF = 128 / KP_BITS, LANES = HALF * (1 + KP_WIDE) };

static inline kp_real kp_scalar_step(kp_real r, kp_real x, kp_real y) {
    if (!KP_DOT) return KP_PAIR(r, x, KP_PAIR_ADD);
    if (!KP_WIDE) return KP_PAIR(r, KP_PAIR(x, y, KP_PAIR_MUL), KP_PAIR_ADD);
#if KP_BITS == 32 && KP_WIDE && KP_DOT
    return kp_fused_lane(x, y, r, 0);
#elif KP_BITS == 64 && KP_WIDE && KP_DOT
    kp_real out = __builtin_fma(x, y, r);
    if (!__builtin_isnan(out)) return out;
    /* FMA231 gives priority to the multipliers, then to the old accumulator. */
    if (__builtin_isnan(x) || __builtin_isnan(y)) return KP_PAIR(x, y, KP_PAIR_ADD);
    if (__builtin_isnan(r)) return KP_PAIR(r, 0, KP_PAIR_ADD);
    return KP_PAIR(0, __builtin_inf(), KP_PAIR_MUL);
#else
    __builtin_unreachable();
#endif
}

static inline kp_quad kp_vector_step(kp_quad r, const kp_real *x, const kp_real *y) {
    kp_quad a = KP_LOAD(x);
    if (!KP_DOT) return r + a;
    kp_quad b = KP_LOAD(y);
    return KP_WIDE ? KP_FMA(r, a, b) : r + a * b;
}

static inline kp_real kp_add_order(kp_real a, kp_real b) {
    return KP_PAIR(a, b, KP_PAIR_ADD);
}

/* The sum adapter passes x twice. In the narrow form the alignment prefix
 * follows the last input pointer. Only its first lane participates. */
static inline kp_real kp_two_acc(const kp_real *x, const kp_real *y, int64_t n) {
    /* A full vector always needs at least two elements. Preserve the
     * horizontal +0 even for a tiny negative product rounded to -0. */
    if (n <= 1) {
        if (!n) return 0;
        return kp_scalar_step(0, *x, *y) + 0;
    }
    kp_real initial = 0, tail = 0;
    if (!KP_WIDE) {
        while (n && ((uintptr_t)y & 15)) {
            initial = kp_scalar_step(initial, *x++, *y++);
            --n;
        }
    }
    /* Groups 14, 8 and 4 alternate A,B. Residual single vectors all go to A. */
    int64_t vectors = n / LANES;
    int64_t paired = (vectors - vectors % 14 % 4) * LANES;
    int64_t end = vectors * LANES;
    kp_quad a = {initial}, b = {0}, hi_a = {0}, hi_b = {0};
    int64_t i = 0;
    for (; i < paired; i += 2 * LANES) {
        a = kp_vector_step(a, x+i, y+i);
        b = kp_vector_step(b, x+i+LANES, y+i+LANES);
        if (KP_WIDE) {
            hi_a = kp_vector_step(hi_a, x+i+HALF, y+i+HALF);
            hi_b = kp_vector_step(hi_b, x+i+LANES+HALF, y+i+LANES+HALF);
        }
    }
    for (; i < end; i += LANES) {
        a = kp_vector_step(a, x+i, y+i);
        if (KP_WIDE) hi_a = kp_vector_step(hi_a, x+i+HALF, y+i+HALF);
    }
    if (!KP_WIDE) tail = a[0];
    for (; i < n; ++i) tail = kp_scalar_step(tail, x[i], y[i]);
    if (!KP_WIDE) a[0] = tail;
    kp_quad v = a + b;
    if (KP_WIDE) v = (kp_quad){tail} + ((hi_b + hi_a) + v);
    kp_real result = v[0] + v[1];
#if KP_BITS == 32
    result += v[2] + v[3];
#endif
    if (!__builtin_isnan(result)) return result;

    /* Addition and FMA propagate NaNs through this entire tree. Recompute
     * only a NaN result, including the precise order of both horizontal adds. */
    kp_real s[2 * LANES] = {initial};
#pragma clang loop vectorize(disable) interleave(disable) unroll(disable)
    for (int64_t j = 0; j < end; ++j) {
        unsigned k = j % (j < paired ? 2 * LANES : LANES);
        s[k] = kp_scalar_step(s[k], x[j], y[j]);
    }
    if (!KP_WIDE) {
        for (int64_t j = end; j < n; ++j) s[0] = kp_scalar_step(s[0], x[j], y[j]);
    }
#pragma clang loop unroll(disable)
    for (int j = 0; j < LANES; ++j) {
        kp_real first = s[j], second = s[j+LANES];
        s[j] = KP_WIDE ? kp_add_order(second, first) : kp_add_order(first, second);
    }
    if (KP_WIDE) {
#pragma clang loop unroll(disable)
        for (int j = 0; j < HALF; ++j)
            s[j] = kp_add_order(j ? 0 : tail, kp_add_order(s[j+HALF], s[j]));
    }
    result = kp_add_order(s[0], s[1]);
#if KP_BITS == 32
    result = kp_add_order(result, kp_add_order(s[2], s[3]));
#endif
    return result;
}

#endif
