/* Explicit element strides with four, two, one snapshot semantics.
 * SPDX-License-Identifier: MulanPSL-2.0
 */
#ifndef KUNPENG_FP_SCALE_STRIDED_H
#define KUNPENG_FP_SCALE_STRIDED_H

#include "vector-fp-mul-map.h"
#include "fp-pair.h"

/* Review both last element indices without wraparound before using this kernel.
 * Each group reads all inputs first. A zero output stride keeps its final store. */
static inline __attribute__((always_inline)) void kp_scale_steps(
        double *dst, uintptr_t dd, double factor, const double *x,
        uintptr_t n, uintptr_t dx, int replay) {
    uintptr_t a = 0, d = 0;
    for (; n >= 4; n -= 4) {
        double s0 = x[a], s1 = x[a + dx], s2 = x[a + 2 * dx], s3 = x[a + 3 * dx];
        dst[d] = replay ? kp_pair_lane_f64(s0, factor, KP_PAIR_MUL) : s0 * factor;
        dst[d + dd] = replay ? kp_pair_lane_f64(s1, factor, KP_PAIR_MUL) : s1 * factor;
        dst[d + 2 * dd] = replay ? kp_pair_lane_f64(s2, factor, KP_PAIR_MUL) : s2 * factor;
        dst[d + 3 * dd] = replay ? kp_pair_lane_f64(s3, factor, KP_PAIR_MUL) : s3 * factor;
        a += 4 * dx;
        d += 4 * dd;
    }
    if (n >= 2) {
        double s0 = x[a], s1 = x[a + dx];
        dst[d] = kp_pair_lane_f64(s0, factor, KP_PAIR_MUL);
        dst[d + dd] = kp_pair_lane_f64(s1, factor, KP_PAIR_MUL);
        a += 2 * dx;
        d += 2 * dd;
    }
    if (n & 1) dst[d] = kp_pair_lane_f64(x[a], factor, KP_PAIR_MUL);
}

static inline __attribute__((always_inline)) void kp_scale_strided(
        double *dst, uintptr_t dd, double factor, const double *x, uintptr_t n, uintptr_t dx) {
    if (dx == 1 && dd == 1) {
        const uint16_t groups[] = {4, 2};
        kp_mul_grouped_f64(dst, x, n, factor, groups, 2, 0, 0);
    } else if (kp_mul_regular_f64(factor)) {
        kp_scale_steps(dst, dd, factor, x, n, dx, 0);
    } else {
        kp_scale_steps(dst, dd, factor, x, n, dx, 1);
    }
}

#endif
