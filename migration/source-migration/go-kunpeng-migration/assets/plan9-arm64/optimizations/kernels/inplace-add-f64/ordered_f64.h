#ifndef KP_ORDERED_F64_H
#define KP_ORDERED_F64_H

#include "fp-pair.h"

/* Fixed eight-element load groups with a possible one-element peel.
 * Neither a four-element store nor a sixteen-element snapshot preserves
 * every partial overlap. Reuse the pair arithmetic and NaN rules. */
static inline __attribute__((always_inline)) void kp_ordered_pair(
        double *dst, const double *lhs, const double *rhs, int64_t n, enum kp_pair_op op)
{
    if (n <= 0)
        return;
    int64_t i = 0;
    if ((uintptr_t)rhs & 15) {
        dst[0] = kp_pair_lane_f64(lhs[0], rhs[0], op);
        i = 1;
    }
#pragma clang loop unroll(disable)
    for (; i <= n - 8; i += 8) {
        float64x2_t r[4];
#pragma clang loop unroll(full)
        for (int j = 0; j < 4; ++j)
            r[j] = kp_pair_vec_f64(lhs + i + 2*j, rhs + i + 2*j, op);
        double high = vmaxvq_f64(vmaxq_f64(vmaxq_f64(r[0], r[1]), vmaxq_f64(r[2], r[3])));
        if (__builtin_expect(high != high, 0)) {
#pragma clang loop unroll(full)
            for (int k = 0; k < 8; ++k)
                r[k/2][k%2] = kp_pair_lane_f64(lhs[i+k], rhs[i+k], op);
        }
#pragma clang loop unroll(full)
        for (int j = 0; j < 4; ++j)
            vst1q_f64(dst + i + 2*j, r[j]);
    }
#pragma clang loop vectorize(disable) interleave(disable)
    for (; i < n; ++i)
        dst[i] = kp_pair_lane_f64(lhs[i], rhs[i], op);
}

#endif
