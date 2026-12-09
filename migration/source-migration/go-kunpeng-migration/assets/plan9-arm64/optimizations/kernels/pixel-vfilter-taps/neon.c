/*
 * NEON port of the vertical multi-tap resample filter, 16 pixels per
 * iteration. Instruction schedule mirrors the reference arm64 loop:
 *   zero four int32 accumulators (VEOR), then per tap one VLD1 of 16 source
 *   bytes, UXTL/UXTL2 unsigned widen to two int16 vectors, one broadcast
 *   weight (VLD1R loads 2 bytes into all 8 half lanes; vdupq_n_s16 is the
 *   register-side equivalent with identical lane values), four SMLAL/SMLAL2
 *   widening accumulate steps covering columns 0..15, then SQRSHRN/SQRSHRN2
 *   #10 into two int16 vectors and a paired VST1 of 32 bytes.
 *
 * Bit-identity contract with scalar.c:
 *   vmlal_s16 accumulates w[t]*sample into int32 lanes exactly like the
 *   scalar int32 multiply-add chain (no overflow inside the documented
 *   operand bound: taps <= 64, |w| <= ~1024, samples <= 255 gives |acc|
 *   <= 2^24);
 *   vqrshrn_n_s32(acc, 10) adds the same 2^9 rounding bias, shifts arithmetic
 *   right 10, and saturates to int16, which equals the scalar
 *   (acc + 0x200) >> 10 followed by the explicit int16 clamp;
 *   the broadcast weight makes all 8 half lanes equal w[t], so the .h4/.h8
 *   view split of the reference (SMLAL with lanes 0..3, SMLAL2 with lanes
 *   4..7 of the same broadcast register) reduces to the four independent
 *   4-column accumulators written here, columns in ascending order.
 * Both tiers write n16 blocks and return nothing.
 */
#include <stdint.h>
#include <arm_neon.h>

void kp_vfilter_taps_neon(int16_t *mid, int64_t mid_len, const uint8_t *src,
                          int64_t src_len, int64_t stride, const int16_t *w,
                          int64_t w_len, int64_t taps, int64_t n16)
{
    int64_t n = n16;
    if (stride <= 0 || taps <= 0)
        return;
    if (n > mid_len / 16)
        n = mid_len / 16;
    if (n > w_len / taps)
        n = w_len / taps;
    {
        int64_t need = (n - 1) * 16 + (taps - 1) * stride + 16;
        if (n > 0 && need > src_len)
            n = (src_len - (taps - 1) * stride - 16) / 16 + 1;
        if (n < 0)
            n = 0;
    }
    for (int64_t blk = 0; blk < n; blk++) {
        const uint8_t *col = src + (uint64_t)blk * 16;
        int32x4_t acc0 = vdupq_n_s32(0);
        int32x4_t acc1 = vdupq_n_s32(0);
        int32x4_t acc2 = vdupq_n_s32(0);
        int32x4_t acc3 = vdupq_n_s32(0);

        for (int64_t t = 0; t < taps; t++) {
            uint8x16_t row = vld1q_u8(col + (uint64_t)t * (uint64_t)stride);
            /* unsigned widen to 16-bit halves (UXTL / UXTL2) */
            int16x8_t slo = vreinterpretq_s16_u16(vmovl_u8(vget_low_u8(row)));
            int16x8_t shi = vreinterpretq_s16_u16(vmovl_u8(vget_high_u8(row)));
            /* broadcast weight, one load-equivalent per tap */
            int16x8_t wt = vdupq_n_s16(w[t]);
            int16x4_t wlo = vget_low_s16(wt);
            int16x4_t whi = vget_high_s16(wt);

            /* signed widening multiply-accumulate (SMLAL / SMLAL2) */
            acc0 = vmlal_s16(acc0, vget_low_s16(slo), wlo);
            acc1 = vmlal_s16(acc1, vget_high_s16(slo), whi);
            acc2 = vmlal_s16(acc2, vget_low_s16(shi), wlo);
            acc3 = vmlal_s16(acc3, vget_high_s16(shi), whi);
        }

        /* signed rounding saturating shift right narrow (SQRSHRN / SQRSHRN2) */
        int16x4_t o0 = vqrshrn_n_s32(acc0, 10);
        int16x4_t o1 = vqrshrn_n_s32(acc1, 10);
        int16x4_t o2 = vqrshrn_n_s32(acc2, 10);
        int16x4_t o3 = vqrshrn_n_s32(acc3, 10);

        int16_t *out = mid + (uint64_t)blk * 16;
        vst1q_s16(out, vcombine_s16(o0, o1));
        vst1q_s16(out + 8, vcombine_s16(o2, o3));
    }

}
