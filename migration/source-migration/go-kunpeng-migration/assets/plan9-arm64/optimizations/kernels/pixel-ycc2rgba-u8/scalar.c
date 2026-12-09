/*
 * Fixed-point YCbCr to RGBA conversion, 8-bit source planes to interleaved
 * 8-bit output, one pixel per iteration.
 *
 * Per pixel, with all arithmetic in int32:
 *   yy1 = y * 65537                     (0x10101 = 2^16 + 1, 16-bit fixed-point y)
 *   cb1 = (int)cb - 128 ; cr1 = (int)cr - 128
 *   R = yy1 + 91881 * cr1
 *   G = yy1 - 22554 * cb1 - 46802 * cr1
 *   B = yy1 + 116130 * cb1
 *
 * Rounding: t = (acc + 0x8000) >> 16, arithmetic (sign-preserving) shift.
 * Saturation equivalence: the SIMD reference performs SQSHRUN #16, which
 * rounds with the same +2^15 bias, shifts arithmetic right, and saturates to
 * int16 lanes, then UQXTN saturates int16 to u8. For this constant set the
 * accumulator stays well inside int32 (max |acc| < 2^25: the positive bound
 * is the B channel 255*65537 + 116130*127 = 31460445, the negative bound is
 * the G channel -8808212 = -(22554+46802)*127), so (acc + 0x8000) >> 16
 * reproduces the SQSHRUN rounding exactly,
 * and the explicit 0..255 clamp reproduces the composed SQSHRUN+UQXTN
 * saturation: any accumulator whose shifted value falls outside int16 also
 * falls outside 0..255 after the two-stage narrow, so a single 0..255 clamp
 * yields the same byte for every input.
 *
 * Layout: dst[4i] = R, dst[4i+1] = G, dst[4i+2] = B, dst[4i+3] = 255.
 * The caller counts 8-pixel groups (n is the per-pixel count here; the SIMD
 * tier consumes 8 pixels per iteration with a scalar tail).
 */
#include <stdint.h>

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

void kp_ycc2rgba_u8_scalar(uint8_t *dst, int64_t dst_len, const uint8_t *y,
                           int64_t y_len, const uint8_t *cb, int64_t cb_len,
                           const uint8_t *cr, int64_t cr_len)
{
    int64_t n = y_len < cb_len ? y_len : cb_len;
    if (n > cr_len)
        n = cr_len;
    if (n > dst_len / 4)
        n = dst_len / 4;
    for (int64_t i = 0; i < n; i++) {
        kp_ycc2rgba_u8_one(dst + 4 * i, y[i], cb[i], cr[i]);
    }
}
