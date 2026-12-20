/* In-place binary64 complex scaling under the default IEEE environment.
 * Keep separate rounding and the first NaN of each operation. No fast-math.
 * SPDX-License-Identifier: MulanPSL-2.0
 */
#ifndef KUNPENG_FP_COMPLEX_SCALE_H
#define KUNPENG_FP_COMPLEX_SCALE_H

#include "fp-pair.h"

static inline __attribute__((always_inline)) float64x2_t kp_complex_scale_lane(
        float64x2_t z, double ar, double ai, int real_only) {
#pragma clang fp contract(off)
    double xr = vgetq_lane_f64(z, 0), xi = vgetq_lane_f64(z, 1);
    double rr = kp_pair_lane_f64(xr, ar, KP_PAIR_MUL);
    double ir = kp_pair_lane_f64(xi, ar, KP_PAIR_MUL);
    if (real_only) return (float64x2_t){rr, ir};
    double ii = kp_pair_lane_f64(xi, ai, KP_PAIR_MUL);
    double ri = kp_pair_lane_f64(xr, ai, KP_PAIR_MUL);
    return (float64x2_t){kp_pair_lane_f64(rr, ii, KP_PAIR_SUB),
                         kp_pair_lane_f64(ri, ir, KP_PAIR_ADD)};
}

/* Keep both components in one register. Negating the second coefficient
 * before the multiply gives -(xi*ai) in round-to-nearest, including signed
 * zero. Replay NaNs in source order before the first store. */
static inline __attribute__((always_inline)) float64x2_t kp_complex_product(
        float64x2_t z, double ar, double ai) {
#pragma clang fp contract(off)
    float64x2_t cross = vmulq_f64(vextq_f64(z, z, 1), (float64x2_t){-ai, ai});
    return vaddq_f64(vmulq_n_f64(z, ar), cross);
}

static inline __attribute__((always_inline)) float64x2x2_t kp_complex_scale_pair(
        float64x2_t a, float64x2_t b, double ar, double ai, int real_only) {
    if (real_only)
        return (float64x2x2_t){{vmulq_n_f64(a, ar), vmulq_n_f64(b, ar)}};
    return (float64x2x2_t){{kp_complex_product(a, ar, ai), kp_complex_product(b, ar, ai)}};
}

/* dx counts complex elements. The caller checks the last index without
 * wraparound when n > 1. With dx == 0 each four-element group scales one
 * snapshot, while each remaining element reads the preceding store. */
static inline __attribute__((always_inline)) void kp_scale_complex128(
        double *x, uintptr_t n, uintptr_t dx, double ar, double ai, int real_only) {
    /* A finite nonzero real factor can neither introduce an invalid
     * product nor compete for NaN priority. A lone NaN keeps its payload. */
    kp_float64 factor = {.value = ar};
    uint64_t mag = factor.bits << 1;
    if (real_only && mag && mag < (0x7ff0000000000000ull << 1)) {
#pragma clang loop unroll(disable)
        for (; n >= 4; n -= 4) {
            float64x2_t a = vld1q_f64(x), b = vld1q_f64(x + 2 * dx);
            float64x2_t c = vld1q_f64(x + 4 * dx), d = vld1q_f64(x + 6 * dx);
            vst1q_f64(x, vmulq_n_f64(a, ar));
            vst1q_f64(x + 2 * dx, vmulq_n_f64(b, ar));
            vst1q_f64(x + 4 * dx, vmulq_n_f64(c, ar));
            vst1q_f64(x + 6 * dx, vmulq_n_f64(d, ar));
            if (n > 4) x += 8 * dx;
        }
#pragma clang loop unroll(disable)
        for (uintptr_t k = 0; k < n; ++k) {
            double *p = x + 2 * (k * dx);
            vst1q_f64(p, vmulq_n_f64(vld1q_f64(p), ar));
        }
        return;
    }
    uintptr_t i = 0;
#pragma clang loop unroll(disable)
    for (; n - i >= 4; i += 4) {
        double *p = x + 2 * (i * dx);
        float64x2_t a = vld1q_f64(p), b = vld1q_f64(p + 2 * dx);
        float64x2_t c = vld1q_f64(p + 4 * dx), d = vld1q_f64(p + 6 * dx);
        float64x2x2_t ab = kp_complex_scale_pair(a, b, ar, ai, real_only);
        float64x2x2_t cd = kp_complex_scale_pair(c, d, ar, ai, real_only);
        /* FMAX propagates NaNs. Any NaN product survives add/subtract, so
         * one check covers every operation before the group's first store. */
        double high = vmaxvq_f64(vmaxq_f64(vmaxq_f64(ab.val[0], ab.val[1]),
                                            vmaxq_f64(cd.val[0], cd.val[1])));
        if (__builtin_expect(high != high, 0)) {
            ab.val[0] = kp_complex_scale_lane(a, ar, ai, real_only);
            ab.val[1] = kp_complex_scale_lane(b, ar, ai, real_only);
            cd.val[0] = kp_complex_scale_lane(c, ar, ai, real_only);
            cd.val[1] = kp_complex_scale_lane(d, ar, ai, real_only);
        }
        vst1q_f64(p, ab.val[0]);
        vst1q_f64(p + 2 * dx, ab.val[1]);
        vst1q_f64(p + 4 * dx, cd.val[0]);
        vst1q_f64(p + 6 * dx, cd.val[1]);
    }
#pragma clang loop vectorize(disable) interleave(disable) unroll(disable)
    for (; i < n; ++i) {
        double *p = x + 2 * (i * dx);
        float64x2_t v = vld1q_f64(p);
        float64x2_t r = real_only ? vmulq_n_f64(v, ar) : kp_complex_product(v, ar, ai);
        double high = vmaxvq_f64(r);
        if (__builtin_expect(high != high, 0))
            r = kp_complex_scale_lane(v, ar, ai, real_only);
        vst1q_f64(p, r);
    }
}

#endif
