/* In-place normalized Walsh-Hadamard transform for bounded finite binary32 inputs.
 * Requires round-to-nearest-even, gradual underflow, unobserved FP flags,
 * no contraction and no reassociation. See the input limits at the entries.
 * SPDX-License-Identifier: MulanPSL-2.0
 */
#ifndef KUNPENG_FWHT_F32_H
#define KUNPENG_FWHT_F32_H

#include <arm_neon.h>

static inline __attribute__((always_inline)) void kp_fwht_pair(float32x4_t *a, float32x4_t *b) {
    float32x4_t sum = vaddq_f32(*a, *b);
    *b = vsubq_f32(*a, *b);
    *a = sum;
}

static inline __attribute__((always_inline)) void kp_fwht_block(float *x, float32x4_t scale) {
#pragma clang fp contract(off)
    float32x4_t v[16];
    /* LD4 makes the first two stages lane-wise. Transpose only after both. */
#pragma clang loop unroll(full)
    for (int i = 0; i < 16; i += 4) {
        float32x4x4_t q = vld4q_f32(x + 4*i);
        float32x4_t a = vmulq_f32(q.val[0], scale);
        float32x4_t b = vmulq_f32(q.val[1], scale);
        float32x4_t c = vmulq_f32(q.val[2], scale);
        float32x4_t d = vmulq_f32(q.val[3], scale);
        kp_fwht_pair(&a, &b);
        kp_fwht_pair(&c, &d);
        kp_fwht_pair(&a, &c);
        kp_fwht_pair(&b, &d);
        float32x4_t ac = vtrn1q_f32(a, b), bd = vtrn2q_f32(a, b);
        float32x4_t eg = vtrn1q_f32(c, d), fh = vtrn2q_f32(c, d);
        v[i]   = vcombine_f32(vget_low_f32(ac), vget_low_f32(eg));
        v[i+1] = vcombine_f32(vget_low_f32(bd), vget_low_f32(fh));
        v[i+2] = vcombine_f32(vget_high_f32(ac), vget_high_f32(eg));
        v[i+3] = vcombine_f32(vget_high_f32(bd), vget_high_f32(fh));
    }
    /* The remaining strides pair entire vectors. */
#pragma clang loop unroll(full)
    for (int h = 1; h < 16; h *= 2) {
#pragma clang loop unroll(full)
        for (int j = 0; j < 8; j++) {
            int i = j + (j & -h);
            kp_fwht_pair(&v[i], &v[i+h]);
        }
    }
#pragma clang loop unroll(full)
    for (int i = 0; i < 16; i++) vst1q_f32(x + 4*i, v[i]);
}

/* Exactly 64 writable floats. All abs(x[i]) < 2^125. */
static inline void kp_fwht64_f32(float *x) {
    kp_fwht_block(x, vdupq_n_f32(0.125f));
}

/* Exactly 256 writable floats. All abs(x[i]) < 2^124. */
static inline void kp_fwht256_f32(float *x) {
#pragma clang loop unroll(disable)
    for (int i = 0; i < 256; i += 64) {
        kp_fwht_block(x + i, vdupq_n_f32(0.0625f));
    }
    /* Keep the last two stages together without changing their order. */
#pragma clang loop unroll(disable)
    for (int i = 0; i < 64; i += 4) {
        float32x4_t a = vld1q_f32(x + i);
        float32x4_t b = vld1q_f32(x + i + 64);
        float32x4_t c = vld1q_f32(x + i + 128);
        float32x4_t d = vld1q_f32(x + i + 192);
        kp_fwht_pair(&a, &b);
        kp_fwht_pair(&c, &d);
        kp_fwht_pair(&a, &c);
        kp_fwht_pair(&b, &d);
        vst1q_f32(x + i, a);
        vst1q_f32(x + i + 64, b);
        vst1q_f32(x + i + 128, c);
        vst1q_f32(x + i + 192, d);
    }
}
#endif

