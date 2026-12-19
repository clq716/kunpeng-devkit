#include <stdint.h>
#include <arm_neon.h>

/* Fixed-width 32-byte whole reversal: dst bytes [0,32) hold src bytes [0,32)
 * in reverse order. Both vector loads complete before either store, so any
 * overlap between dst and src stays correct; vld1q_u8 reads unaligned src.
 * Lengths are ABI slots only. */
void ReverseBytes32NEON(uint64_t *dst, int64_t dlen, const uint8_t *src, int64_t slen) {
    (void)dlen;
    (void)slen;
    uint8x16_t lo = vld1q_u8(src);
    uint8x16_t hi = vld1q_u8(src + 16);
    uint8x16_t out_hi = vextq_u8(vrev64q_u8(hi), vrev64q_u8(hi), 8);
    uint8x16_t out_lo = vextq_u8(vrev64q_u8(lo), vrev64q_u8(lo), 8);
    vst1q_u8((uint8_t *)dst + 16, out_lo);
    vst1q_u8((uint8_t *)dst, out_hi);
}
