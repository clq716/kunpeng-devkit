/* Ordered binary add. The caller proves lengths and alignment prefix.
 * For overlapping grouped inputs, use independent scratch sized for the largest group.
 * A group of at least 64 bytes holds its last 64 separately. Smaller groups use full scratch.
 * For sequential writes pass zero count and no scratch. No access extends past n.
 * SPDX-License-Identifier: MulanPSL-2.0
 */
#ifndef KUNPENG_PAIR_ADD_H
#define KUNPENG_PAIR_ADD_H
#include "../fp-pair.h"

static inline __attribute__((always_inline)) void kp_add_pair_f32(float *dst, const float *lhs, const float *rhs,
        int64_t n, int64_t prefix, const uint16_t *groups, unsigned count, float *scratch) {
    kp_pair_f32(dst, lhs, rhs, n, prefix, groups, count, scratch, KP_PAIR_ADD);
}

static inline __attribute__((always_inline)) void kp_add_pair_f64(double *dst, const double *lhs, const double *rhs,
        int64_t n, int64_t prefix, const uint16_t *groups, unsigned count, double *scratch) {
    kp_pair_f64(dst, lhs, rhs, n, prefix, groups, count, scratch, KP_PAIR_ADD);
}

#endif
