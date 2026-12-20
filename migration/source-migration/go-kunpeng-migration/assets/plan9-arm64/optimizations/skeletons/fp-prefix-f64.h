/* Ordered prefix scans (cumulative sum and product) for binary64 under the
 * default FP environment. A group of four is snapshotted as two ordered
 * pairs, and any NaN or invalid result replays the whole group through
 * kp_pair_lane_f64 before the first store of that group. The outputs of a
 * pair keep the item-first operand order while the carry keeps the p-first
 * order, which differ once both operands are NaNs.
 * SPDX-License-Identifier: MulanPSL-2.0
 */
#ifndef KUNPENG_FP_PREFIX_F64_H
#define KUNPENG_FP_PREFIX_F64_H

#include "fp-pair.h"

/* Pair sums of two consecutive lanes: {lo0 op lo1, hi0 op hi1}. */
static inline __attribute__((always_inline)) float64x2_t kp_prefix_pairs_f64(
        float64x2_t lo, float64x2_t hi, enum kp_pair_op op)
{
    if (op == KP_PAIR_ADD)
        return vpaddq_f64(lo, hi);
    return vmulq_f64(vzip1q_f64(lo, hi), vzip2q_f64(lo, hi));
}

/* Apply the carry to the {first item, pair sum} lanes: item-first order. */
static inline __attribute__((always_inline)) float64x2_t kp_prefix_apply_f64(
        float64x2_t items, float64x2_t carry, enum kp_pair_op op)
{
    if (op == KP_PAIR_ADD)
        return vaddq_f64(items, carry);
    return vmulq_f64(items, carry);
}

/* Advance the carry across one pair sum: p-first order. */
static inline __attribute__((always_inline)) double kp_prefix_carry_f64(
        double carry, double q, enum kp_pair_op op)
{
    if (op == KP_PAIR_ADD)
        return carry + q;
    return carry * q;
}

/* One group: {lo0, lo1} and {hi0, hi1} are already loaded and nothing is
 * stored until the NaN check passes. Returns the carry entering the next
 * group. FMAX propagates NaNs; never replace it with FMAXNM. */
static inline __attribute__((always_inline)) double kp_prefix_group_f64(
        double *dst, int64_t i, float64x2_t lo, float64x2_t hi, double p,
        enum kp_pair_op op)
{
    float64x2_t pairs = kp_prefix_pairs_f64(lo, hi, op);
    float64x2_t o01 = kp_prefix_apply_f64(vzip1q_f64(lo, pairs), vdupq_n_f64(p), op);
    double carry = kp_prefix_carry_f64(p, vgetq_lane_f64(pairs, 0), op);
    float64x2_t o23 = kp_prefix_apply_f64(vcopyq_laneq_f64(hi, 1, pairs, 1), vdupq_n_f64(carry), op);
    double high = vmaxvq_f64(vmaxq_f64(o01, o23));
    if (__builtin_expect(high != high, 0)) {
        /* Replay in exact scalar order. The second output takes the payload
         * of the pair sum, the carry takes the payload of the old carry. */
        double a = vgetq_lane_f64(lo, 0), b = vgetq_lane_f64(lo, 1);
        double c = vgetq_lane_f64(hi, 0), d = vgetq_lane_f64(hi, 1);
        double q1 = kp_pair_lane_f64(a, b, op);
        double q2 = kp_pair_lane_f64(c, d, op);
        dst[i] = kp_pair_lane_f64(a, p, op);
        dst[i + 1] = kp_pair_lane_f64(q1, p, op);
        carry = kp_pair_lane_f64(p, q1, op);
        dst[i + 2] = kp_pair_lane_f64(c, carry, op);
        dst[i + 3] = kp_pair_lane_f64(q2, carry, op);
        return kp_pair_lane_f64(carry, q2, op);
    }
    vst1q_f64(dst + i, o01);
    vst1q_f64(dst + i + 2, o23);
    return kp_prefix_carry_f64(carry, vgetq_lane_f64(pairs, 1), op);
}

/* Shared ordered-prefix core. The add variant starts from positive zero and
 * still rounds the first sum; the mul variant copies the first element bit
 * for bit into the destination and the carry before reading anything else.
 * Every group reads its four inputs before the group stores, and the tail
 * stays strictly item by item. */
static inline __attribute__((always_inline)) int64_t kp_prefix_run_f64(
        double *dst, int64_t nd, const double *s, int64_t ns, enum kp_pair_op op)
{
    int64_t n = nd < ns ? nd : ns;
    int64_t i = 0;
    double p = 0.0;
    if (n <= 0)
        return 0;
    if (op == KP_PAIR_MUL) {
        p = s[0];
        dst[0] = p;
        i = 1;
    }
#pragma clang loop unroll(disable)
    for (; i <= n - 4; i += 4)
        p = kp_prefix_group_f64(dst, i, vld1q_f64(s + i), vld1q_f64(s + i + 2), p, op);
#pragma clang loop vectorize(disable) interleave(disable)
    for (; i < n; ++i) {
        p = kp_pair_lane_f64(p, s[i], op);
        dst[i] = p;
    }
    return n;
}

static inline int64_t kp_prefix_add_f64(double *dst, int64_t nd, const double *s, int64_t ns)
{
    return kp_prefix_run_f64(dst, nd, s, ns, KP_PAIR_ADD);
}

static inline int64_t kp_prefix_mul_f64(double *dst, int64_t nd, const double *s, int64_t ns)
{
    return kp_prefix_run_f64(dst, nd, s, ns, KP_PAIR_MUL);
}

#endif
