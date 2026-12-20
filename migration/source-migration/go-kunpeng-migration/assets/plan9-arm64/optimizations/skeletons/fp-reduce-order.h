/* Ordered binary64 reductions under the default FP environment.
 * Both paths keep the same eight lanes. A non-finite result triggers
 * an ordered replay for NaN payloads and SSE MAX tie/unordered rules.
 * SPDX-License-Identifier: MulanPSL-2.0
 */
#ifndef KUNPENG_FP_REDUCE_ORDER_H
#define KUNPENG_FP_REDUCE_ORDER_H

#include "fp-pair.h"

static inline __attribute__((always_inline)) double kp_sum_step(double a, double b, int absolute, int replay)
{
    if (!replay)
        return a + (absolute ? __builtin_fabs(b) : b);
    double plus = kp_pair_lane_f64(a, b, KP_PAIR_ADD);
    if (!absolute)
        return plus;
    double minus = kp_pair_lane_f64(a, b, KP_PAIR_SUB);
    return plus > minus ? plus : minus;
}

static inline __attribute__((always_inline)) float64x2_t kp_sum_pair(
        float64x2_t a, float64x2_t b, int absolute, int replay)
{
    if (!replay)
        return vaddq_f64(a, absolute ? vabsq_f64(b) : b);
    return (float64x2_t){kp_sum_step(a[0], b[0], absolute, 1), kp_sum_step(a[1], b[1], absolute, 1)};
}

static inline __attribute__((always_inline)) double kp_abs_fold(const float64x2_t r[4], int replay)
{
    // The original high lane is the first operand of the horizontal add.
    float64x2_t left = kp_sum_pair(r[0], r[1], 0, replay);
    float64x2_t right = kp_sum_pair(r[3], r[2], 0, replay);
    float64x2_t both = kp_sum_pair(left, right, 0, replay);
    return kp_sum_step(both[1], both[0], 0, replay);
}

static inline __attribute__((always_inline)) double kp_sum_order(
        const double *x, int64_t n, int absolute, int replay)
{
    float64x2_t r[4] = {0};
    int64_t i = 0;
    if (!absolute && n && ((uintptr_t)x & 15)) {
        r[0][0] = kp_sum_step(0, x[0], 0, replay);
        i = 1;
        if (i == n)
            return r[0][0];
    }
    // Two consecutive groups of eight feed the same lanes in the same order.
#pragma clang loop unroll(disable)
    for (; i <= n - 8; i += 8) {
#pragma clang loop unroll(full)
        for (int j = 0; j < 4; ++j)
            r[j] = kp_sum_pair(r[j], vld1q_f64(x + i + 2*j), absolute, replay);
    }
    if (absolute) {
        double sum = kp_abs_fold(r, replay);
#pragma clang loop unroll(disable)
        for (; i < n; ++i)
            sum = kp_sum_step(sum, x[i], 1, replay);
        return sum;
    }

    r[0] = kp_sum_pair(r[0], r[3], 0, replay);
    r[1] = kp_sum_pair(r[1], r[2], 0, replay);
    if (n - i >= 4) {
        r[0] = kp_sum_pair(r[0], vld1q_f64(x + i), 0, replay);
        r[1] = kp_sum_pair(r[1], vld1q_f64(x + i + 2), 0, replay);
        i += 4;
    }
    r[0] = kp_sum_pair(r[0], r[1], 0, replay);
    if (n - i >= 2) {
        r[0] = kp_sum_pair(r[0], vld1q_f64(x + i), 0, replay);
        i += 2;
    }
    double sum = kp_sum_step(r[0][0], r[0][1], 0, replay);
    return i < n ? kp_sum_step(sum, x[i], 0, replay) : sum;
}

#endif
