#include <stdint.h>

/* 8-tap fixed-point horizontal resampler (picscale-style), scalar reference tier.
 * For each output k: out[k] = clamp_u8(round_right_shift_16(sum_t w[k*8+t] * mid[start[k]+t])).
 * Products widen to int32 (SMULL/SMLAL2 semantics); the rounding shift adds 0x8000
 * before the arithmetic shift, replicating SQRSHRUN #16; the explicit 0..255 clamp
 * equals the SQRSHRUN+UQXTN saturation chain for this input range.
 * Contract: start[k] >= 0 and start[k]+7 indexes valid mid samples; w has 8*n valid
 * entries; the caller keeps per-output sums within int32 (normalized weights), where
 * acc + 0x8000 cannot overflow and the shift is exact. Reads mid[start[k]..start[k]+7]
 * only; writes out[0..n). n = 0 writes nothing and returns 0. */
void kp_pixel_hfilter8_scalar(uint8_t *out, int64_t out_len, const int16_t *mid,
                              int64_t mid_len, const int32_t *start, int64_t start_len,
                              const int16_t *w, int64_t w_len, int64_t n8)
{
    int64_t n = n8;
    if (n > start_len)
        n = start_len;
    if (n > out_len)
        n = out_len;
    if (n > w_len / 8)
        n = w_len / 8;
    for (int64_t k = 0; k < n; k++) {
        int32_t acc = 0;
        const int64_t base = (int64_t)start[k];
        if (base < 0 || base + 8 > mid_len) {
            out[k] = 0;
            continue;
        }
        const int16_t *wk = w + (k << 3);
        for (int t = 0; t < 8; t++) {
            acc += (int32_t)wk[t] * (int32_t)mid[base + (int64_t)t];
        }
        int32_t r = (acc + 0x8000) >> 16;
        if (r < 0) {
            r = 0;
        }
        if (r > 255) {
            r = 255;
        }
        out[k] = (uint8_t)r;
    }
}
