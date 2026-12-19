#include <stdint.h>
#include "codec_ops.h"

/* Fixed-width 32-byte whole reversal: dst bytes [0,32) hold src bytes [0,32)
 * in reverse order. dst may alias src at any offset, and src may be unaligned:
 * all four loads precede any store. Lengths are ABI slots only; the operation
 * is always the same 32-byte transform. */
void ReverseBytes32Scalar(uint64_t *dst, int64_t dlen, const uint8_t *src, int64_t slen) {
    (void)dlen;
    (void)slen;
    uint64_t r0, r1, r2, r3;
    __builtin_memcpy(&r0, src, 8);
    __builtin_memcpy(&r1, src + 8, 8);
    __builtin_memcpy(&r2, src + 16, 8);
    __builtin_memcpy(&r3, src + 24, 8);
    dst[3] = kp_bswap64_word(r0);
    dst[2] = kp_bswap64_word(r1);
    dst[1] = kp_bswap64_word(r2);
    dst[0] = kp_bswap64_word(r3);
}
