#include <stdint.h>
#include <arm_neon.h>

/* NEON tier: 8 int16 lanes per iteration. SMULL widens v*m to 32 bits,
 * SSHR (#16+k) keeps the floor quotient signed (arithmetic shift; a logical
 * shift would overstate the quotient of negative lanes), the quotient is
 * narrowed back to 16 bits (|t| stays tiny) and MLS subtracts t*q from v.
 * k is a runtime parameter, so the shift is expressed as SSHL with a
 * negative lane count (vshlq_s32 with -shift), which performs the same
 * per-lane arithmetic right shift for signed lanes. All baseline NEON, no
 * feature macros. Parameter and fail-safe contract identical to the scalar
 * tier; v >= 0 lands in [0, q) and negative multiples of q map to q, the
 * mother-asm floor idiom. */
void kp_barrett_reduce_i16_neon(int16_t *p, int64_t plen, int32_t q, int32_t m, int32_t k) {
    if (q <= 0 || q > 32767 || m < -32768 || m > 32767 || k < 0 || k > 15) {
        return;
    }
    const int32_t shift = 16 + k;
    const int32x4_t negshift = vdupq_n_s32(-shift);
    const int16x8_t qv = vdupq_n_s16((int16_t)q);
    const int16x8_t mv = vdupq_n_s16((int16_t)m);
    int64_t i = 0;
    for (; i + 8 <= plen; i += 8) {
        int16x8_t v = vld1q_s16(p + i);
        int32x4_t lo = vmull_s16(vget_low_s16(v), vget_low_s16(mv));
        int32x4_t hi = vmull_high_s16(v, mv);
        lo = vshlq_s32(lo, negshift);
        hi = vshlq_s32(hi, negshift);
        int16x8_t t = vcombine_s16(vqmovn_s32(lo), vqmovn_s32(hi));
        vst1q_s16(p + i, vmlsq_s16(v, t, qv));
    }
    for (; i < plen; i++) {
        int32_t v = p[i];
        int32_t t = (v * m) >> shift;
        p[i] = (int16_t)(v - t * q);
    }
}
