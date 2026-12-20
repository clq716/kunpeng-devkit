/* Fixed-size polynomial maps for binary32, one source block per call.
 * Compile with strict_fp to preserve each rounding step.
 * SPDX-License-Identifier: MulanPSL-2.0
 */
#ifndef KUNPENG_FP_BLOCK_POLY_H
#define KUNPENG_FP_BLOCK_POLY_H

#include <arm_neon.h>
#include <stdint.h>

static inline float32x4_t kp_constant(uint32_t bits)
{
    return vreinterpretq_f32_u32(vdupq_n_u32(bits));
}

static inline float32x4_t kp_horner(float32x4_t p, float32x4_t x, uint32_t bits)
{
    return vaddq_f32(vmulq_f32(p, x), kp_constant(bits));
}

static inline float32x4_t kp_exp4(float32x4_t x)
{
    /* MINPS returns its second operand for unordered comparisons. */
    float32x4_t hi = kp_constant(0x42b0c0a5);
    x = vbslq_f32(vcltq_f32(x, hi), x, hi);
    x = vmaxq_f32(x, kp_constant(0xc2b0c0a5));

    /* The clamped range ensures floor == trunc - (value < trunc). */
    float32x4_t v = vaddq_f32(vmulq_f32(x, kp_constant(0x3fb8aa3b)), vdupq_n_f32(0.5f));
    float32x4_t e = vrndmq_f32(v);
    float32x4_t u = vaddq_f32(x, vmulq_f32(e, kp_constant(0xbf318000)));
    u = vaddq_f32(u, vmulq_f32(e, kp_constant(0x395e8083)));
    float32x4_t p = kp_constant(0x39506967);
    p = kp_horner(p, u, 0x3ab743ce);
    p = kp_horner(p, u, 0x3c088908);
    p = kp_horner(p, u, 0x3d2aa9c1);
    p = kp_horner(p, u, 0x3e2aaaaa);
    p = kp_horner(p, u, 0x3f000000);
    p = vaddq_f32(u, vmulq_f32(vmulq_f32(u, u), p));
    p = vaddq_f32(p, vdupq_n_f32(1.0f));

    uint32x4_t power = vshlq_n_u32(vreinterpretq_u32_s32(vcvtq_s32_f32(e)), 23);
    power = vaddq_u32(power, vdupq_n_u32(0x3f800000));
    return vmulq_f32(p, vreinterpretq_f32_u32(power));
}

static inline float32x4_t kp_log4(float32x4_t x)
{
    uint32x4_t invalid = vcleq_f32(x, vdupq_n_f32(0.0f));
    float32x4_t lo = kp_constant(0x00800000);
    x = vbslq_f32(vcgtq_f32(x, lo), x, lo);
    uint32x4_t bits = vreinterpretq_u32_f32(x);
    int32x4_t power = vreinterpretq_s32_u32(vshrq_n_u32(bits, 23));
    float32x4_t one = vdupq_n_f32(1.0f);
    float32x4_t e = vaddq_f32(vcvtq_f32_s32(vsubq_s32(power, vdupq_n_s32(127))), one);
    bits = vorrq_u32(vandq_u32(bits, vdupq_n_u32(0x807fffff)), vdupq_n_u32(0x3f000000));
    float32x4_t m = vreinterpretq_f32_u32(bits);
    uint32x4_t small = vcltq_f32(m, kp_constant(0x3f3504f3));
    float32x4_t u = vaddq_f32(vsubq_f32(m, one), vreinterpretq_f32_u32(vandq_u32(small, bits)));
    e = vsubq_f32(e, vbslq_f32(small, one, vdupq_n_f32(0.0f)));

    float32x4_t z = vmulq_f32(u, u);
    float32x4_t p = kp_constant(0x3d9021bb);
    p = kp_horner(p, u, 0xbdebd1b8);
    p = kp_horner(p, u, 0x3def251a);
    p = kp_horner(p, u, 0xbdfe5d4f);
    p = kp_horner(p, u, 0x3e11e9bf);
    p = kp_horner(p, u, 0xbe2aae50);
    p = kp_horner(p, u, 0x3e4cceac);
    p = kp_horner(p, u, 0xbe7ffffc);
    p = kp_horner(p, u, 0x3eaaaaaa);
    p = vmulq_f32(vmulq_f32(p, u), z);
    p = vaddq_f32(p, vmulq_f32(e, kp_constant(0xb95e8083)));
    p = vaddq_f32(p, vmulq_f32(z, vdupq_n_f32(-0.5f)));
    p = vaddq_f32(vmulq_f32(e, kp_constant(0x3f318000)), vaddq_f32(u, p));
    /* The caller owns any correction of log(0). */
    return vreinterpretq_f32_u32(vorrq_u32(vreinterpretq_u32_f32(p), invalid));
}

#endif
