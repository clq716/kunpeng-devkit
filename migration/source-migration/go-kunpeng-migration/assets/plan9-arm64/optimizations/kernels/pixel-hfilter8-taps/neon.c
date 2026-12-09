#include <stdint.h>
#include <arm_neon.h>

/* 8-tap fixed-point horizontal resampler (picscale-style), NEON tier, faithful port of
 * the 8-outputs-per-iteration arm64 assembly. Per 8-output group: 8 rows of 8 int16
 * samples are gathered via vld1q_s16 from mid + start[k..k+7] (byte address base + 2*start,
 * identical to the source VLD1 (R6) addressing), 64 int16 weights are consumed in two
 * 4-register slabs (64 bytes each, the VLD1.P 64(R3) pair). Widening multiply-add runs
 * as vmull_s16 on low halves plus vmlal_high_s16 (SMULL + SMLAL2), the pairwise ADDP
 * reduction tree is replicated with a vpaddq_s32 chain, and SQRSHRUN #16 is replicated
 * as +0x8000 then arithmetic right shift with an explicit 0..255 clamp; the narrowing
 * store path vqmovun_s32 + vqmovn_u16 matches the SQRSHRUN+UQXTN output domain exactly.
 * Bit-identical to kp_pixel_hfilter8_scalar wherever the per-output sum and sum+0x8000
 * stay within int32 (normalized-weight contract); identical clamping elsewhere because
 * negative shifted lanes clamp to 0 before any unsigned narrowing.
 * Contract: start[k] >= 0; w has 8*n valid entries; writes out[0..n); n = 0 writes nothing.
 * Tail loop (n not a multiple of 8) uses the scalar body so total n is covered. */
void kp_pixel_hfilter8_neon(uint8_t *out, int64_t out_len, const int16_t *mid,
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
    const int32x4_t rounding = vdupq_n_s32(0x8000);
    const int32x4_t lo_bound = vdupq_n_s32(0);
    const int32x4_t hi_bound = vdupq_n_s32(255);

    int64_t k = 0;
    for (; k + 8 <= n; k += 8) {
        int safe = 1;
        for (int i = 0; i < 8; i++) {
            int64_t b = (int64_t)start[k + (int64_t)i];
            if (b < 0 || b + 8 > mid_len) {
                safe = 0;
                break;
            }
        }
        if (!safe) {
            break;
        }
        const int16_t *wp = w + (k << 3);
        int32x4_t acc[8];
        for (int i = 0; i < 8; i++) {
            int16x8_t row = vld1q_s16(mid + start[k + (int64_t)i]);
            int16x8_t wv = vld1q_s16(wp + (int64_t)i * 8);
            acc[i] = vmull_s16(vget_low_s16(row), vget_low_s16(wv));
            acc[i] = vmlal_high_s16(acc[i], row, wv);
        }
        int32x4_t ab = vpaddq_s32(acc[0], acc[1]);
        int32x4_t cd = vpaddq_s32(acc[2], acc[3]);
        int32x4_t ef = vpaddq_s32(acc[4], acc[5]);
        int32x4_t gh = vpaddq_s32(acc[6], acc[7]);
        int32x4_t lo_sums = vpaddq_s32(ab, cd); /* out k+0 .. k+3 */
        int32x4_t hi_sums = vpaddq_s32(ef, gh); /* out k+4 .. k+7 */

        int32x4_t r0 = vshrq_n_s32(vaddq_s32(lo_sums, rounding), 16);
        int32x4_t r1 = vshrq_n_s32(vaddq_s32(hi_sums, rounding), 16);
        r0 = vminq_s32(vmaxq_s32(r0, lo_bound), hi_bound);
        r1 = vminq_s32(vmaxq_s32(r1, lo_bound), hi_bound);
        uint16x8_t narrow16 = vcombine_u16(vqmovun_s32(r0), vqmovun_s32(r1));
        vst1_u8(out + k, vqmovn_u16(narrow16));
    }

    for (; k < n; k++) {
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
