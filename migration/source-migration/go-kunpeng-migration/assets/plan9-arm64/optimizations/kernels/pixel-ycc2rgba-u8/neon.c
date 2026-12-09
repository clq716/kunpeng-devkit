/*
 * NEON port of the fixed-point YCbCr to RGBA kernel, 8 pixels per iteration.
 * Instruction schedule mirrors the reference arm64 loop:
 *   VLD1 8 bytes per plane, UXTL widen to 16-bit lanes, subtract the 128
 *   chroma bias in 16-bit signed lanes, SXTL/SXTL2 widen to 32-bit, multiply
 *   and multiply-accumulate with the four fixed-point constants, add the
 *   0x8000 rounding bias, arithmetic shift right 16, clamp to 0..255, narrow,
 *   and VST4-store R,G,B,A interleaved (32 bytes per iteration).
 *
 * Bit-identity contract with scalar.c:
 *   vmulq/vmlaq/vmlsq in int32 lanes reproduce the scalar int32 arithmetic
 *   exactly (accumulator bound < 2^25 for this constant set, no overflow);
 *   vshrq_n_s32 is the arithmetic shift, so
 *   vshrq_n_s32(vaddq_s32(acc, 0x8000), 16) equals (acc + 0x8000) >> 16;
 *   vmaxq/vminq clamp 0..255 where the reference SQSHRUN #16 + UQXTN chain
 *   saturates, lane for lane; the final plain vmovn is exact because every
 *   lane is already inside 0..255.
 *   vst4_u8 writes val[0..3] as the first through fourth byte of each
 *   4-byte group, matching the VST4 register order R,G,B,A.
 */
#include <stdint.h>
#include <arm_neon.h>

static void kp_ycc2rgba_u8_one(uint8_t *dst, uint8_t yv, uint8_t cbv, uint8_t crv)
{
    int32_t yy1 = (int32_t)yv * 65537;
    int32_t cb1 = (int32_t)cbv - 128;
    int32_t cr1 = (int32_t)crv - 128;
    int32_t r = yy1 + 91881 * cr1;
    int32_t g = yy1 - 22554 * cb1 - 46802 * cr1;
    int32_t b = yy1 + 116130 * cb1;

    int32_t r16 = (r + 0x8000) >> 16;
    int32_t g16 = (g + 0x8000) >> 16;
    int32_t b16 = (b + 0x8000) >> 16;

    if (r16 < 0) {
        r16 = 0;
    }
    if (r16 > 255) {
        r16 = 255;
    }
    if (g16 < 0) {
        g16 = 0;
    }
    if (g16 > 255) {
        g16 = 255;
    }
    if (b16 < 0) {
        b16 = 0;
    }
    if (b16 > 255) {
        b16 = 255;
    }

    dst[0] = (uint8_t)r16;
    dst[1] = (uint8_t)g16;
    dst[2] = (uint8_t)b16;
    dst[3] = 255;
}

void kp_ycc2rgba_u8_neon(uint8_t *dst, int64_t dst_len, const uint8_t *y,
                         int64_t y_len, const uint8_t *cb, int64_t cb_len,
                         const uint8_t *cr, int64_t cr_len)
{
    int64_t n = y_len < cb_len ? y_len : cb_len;
    if (n > cr_len)
        n = cr_len;
    if (n > dst_len / 4)
        n = dst_len / 4;
    const int16x8_t k128 = vdupq_n_s16(128);
    const int32x4_t kround = vdupq_n_s32(0x8000);
    const int32x4_t k0 = vdupq_n_s32(0);
    const int32x4_t k255 = vdupq_n_s32(255);
    const uint8x8_t kalpha = vdup_n_u8(255);

    int64_t i = 0;
    for (; i + 8 <= n; i += 8) {
        uint8x8_t y8 = vld1_u8(y + i);
        uint8x8_t cb8 = vld1_u8(cb + i);
        uint8x8_t cr8 = vld1_u8(cr + i);

        /* unsigned widen to 16-bit lanes (UXTL) */
        int16x8_t y16 = vreinterpretq_s16_u16(vmovl_u8(y8));
        int16x8_t cb16 = vsubq_s16(vreinterpretq_s16_u16(vmovl_u8(cb8)), k128);
        int16x8_t cr16 = vsubq_s16(vreinterpretq_s16_u16(vmovl_u8(cr8)), k128);

        /* signed widen to 32-bit halves (SXTL / SXTL2) */
        int32x4_t ylo = vmovl_s16(vget_low_s16(y16));
        int32x4_t yhi = vmovl_s16(vget_high_s16(y16));
        int32x4_t cblo = vmovl_s16(vget_low_s16(cb16));
        int32x4_t cbhi = vmovl_s16(vget_high_s16(cb16));
        int32x4_t crlo = vmovl_s16(vget_low_s16(cr16));
        int32x4_t crhi = vmovl_s16(vget_high_s16(cr16));

        /* yy1 = y * 65537 per lane */
        int32x4_t yylo = vmulq_n_s32(ylo, 65537);
        int32x4_t yyhi = vmulq_n_s32(yhi, 65537);

        int32x4_t rlo = vmlaq_n_s32(yylo, crlo, 91881);
        int32x4_t rhi = vmlaq_n_s32(yyhi, crhi, 91881);
        int32x4_t glo = vmlsq_n_s32(yylo, cblo, 22554);
        int32x4_t ghi = vmlsq_n_s32(yyhi, cbhi, 22554);
        glo = vmlsq_n_s32(glo, crlo, 46802);
        ghi = vmlsq_n_s32(ghi, crhi, 46802);
        int32x4_t blo = vmlaq_n_s32(yylo, cblo, 116130);
        int32x4_t bhi = vmlaq_n_s32(yyhi, cbhi, 116130);

        /* round: (acc + 0x8000) >> 16, arithmetic shift right */
        rlo = vshrq_n_s32(vaddq_s32(rlo, kround), 16);
        rhi = vshrq_n_s32(vaddq_s32(rhi, kround), 16);
        glo = vshrq_n_s32(vaddq_s32(glo, kround), 16);
        ghi = vshrq_n_s32(vaddq_s32(ghi, kround), 16);
        blo = vshrq_n_s32(vaddq_s32(blo, kround), 16);
        bhi = vshrq_n_s32(vaddq_s32(bhi, kround), 16);

        /* clamp to 0..255 (equals SQSHRUN int16 saturation + UQXTN u8 saturation) */
        rlo = vminq_s32(vmaxq_s32(rlo, k0), k255);
        rhi = vminq_s32(vmaxq_s32(rhi, k0), k255);
        glo = vminq_s32(vmaxq_s32(glo, k0), k255);
        ghi = vminq_s32(vmaxq_s32(ghi, k0), k255);
        blo = vminq_s32(vmaxq_s32(blo, k0), k255);
        bhi = vminq_s32(vmaxq_s32(bhi, k0), k255);

        /* narrow, then interleave R,G,B,A with the opaque alpha lane */
        int16x8_t r16 = vcombine_s16(vmovn_s32(rlo), vmovn_s32(rhi));
        int16x8_t g16 = vcombine_s16(vmovn_s32(glo), vmovn_s32(ghi));
        int16x8_t b16 = vcombine_s16(vmovn_s32(blo), vmovn_s32(bhi));

        uint8x8x4_t quad;
        quad.val[0] = vmovn_u16(vreinterpretq_u16_s16(r16));
        quad.val[1] = vmovn_u16(vreinterpretq_u16_s16(g16));
        quad.val[2] = vmovn_u16(vreinterpretq_u16_s16(b16));
        quad.val[3] = kalpha;
        vst4_u8(dst + 4 * i, quad);
    }

    for (; i < n; i++) {
        kp_ycc2rgba_u8_one(dst + 4 * i, y[i], cb[i], cr[i]);
    }
}
