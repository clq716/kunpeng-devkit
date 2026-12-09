/*
 * Vertical multi-tap resample filter, unsigned 8-bit rows to signed 16-bit
 * intermediate, one 16-pixel column block per iteration.
 *
 * Per output column block j of 16 pixels (n counts blocks, matching the
 * reference n16 contract):
 *   acc[0..15] = 0  (int32)
 *   for t in 0..taps-1:
 *       acc[k] += w[t] * (int)src[t*stride + 16*j + k]   (u8 widened to int)
 *   out[k] = sat_i16((acc[k] + 0x200) >> 10)
 *
 * Rounding: the +0x200 bias before the arithmetic shift right 10 reproduces
 * the SQRSHRN #10 rounding bit exactly (add 2^(10-1), shift arithmetic right).
 * Saturation equivalence: SQRSHRN saturates the shifted value to int16 lanes.
 * With the documented operand bound (taps <= 64, |w| <= ~1024, samples <= 255)
 * the accumulator stays inside int32 without overflow (max |acc| =
 * 64 * 1024 * 255 = 16711680 < 2^24), so the only saturation that can engage
 * is the shift-bound int16 clamp implemented here; the explicit int16 clamp
 * therefore equals SQRSHRN saturation for every input inside the bound.
 *
 * Layout: 16 int16 (32 bytes) written per block, columns in ascending order.
 * Both tiers write n16 blocks and return nothing.
 */
#include <stdint.h>

void kp_vfilter_taps_scalar(int16_t *mid, int64_t mid_len, const uint8_t *src,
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
        int32_t acc[16];
        for (int k = 0; k < 16; k++) {
            acc[k] = 0;
        }
        for (int64_t t = 0; t < taps; t++) {
            const uint8_t *row = col + (uint64_t)t * (uint64_t)stride;
            int32_t wt = w[t];
            for (int k = 0; k < 16; k++) {
                acc[k] += wt * (int32_t)row[k];
            }
        }
        for (int k = 0; k < 16; k++) {
            int32_t v = (acc[k] + 0x200) >> 10;
            if (v < -32768) {
                v = -32768;
            }
            if (v > 32767) {
                v = 32767;
            }
            mid[(uint64_t)blk * 16 + (uint64_t)k] = (int16_t)v;
        }
    }

}
