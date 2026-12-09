/* pixel-swizzle-br-u8 NEON tier.
 * Same semantics as the scalar tier: in-place exchange of bytes 0 and 2 in
 * every 4-byte pixel, no-op when len is not a multiple of 4.
 * 16 bytes per iteration through a per-pixel index table shuffle; the last
 * 4..12 bytes go through the scalar exchange. */
#include <stdint.h>
#include <arm_neon.h>

void kp_swizzle_br_u8_neon(uint8_t *p, int64_t n)
{
    if (n <= 0 || (n & 3) != 0) {
        return;
    }
    /* Per-pixel index table: swap lanes 0 and 2 inside each 4-byte group. */
    static const uint8_t tbl[16] = {
        2, 1, 0, 3, 6, 5, 4, 7, 10, 9, 8, 11, 14, 13, 12, 15
    };
    const uint8x16_t idx = vld1q_u8(tbl);
    int64_t i = 0;
    for (; i + 16 <= n; i += 16) {
        uint8x16_t v = vld1q_u8(p + i);
        vst1q_u8(p + i, vqtbl1q_u8(v, idx));
    }
    int64_t pixels = n >> 2;
    for (i = (i >> 2); i < pixels; i++) {
        uint8_t *q = p + 4 * i;
        uint8_t t = q[0];
        q[0] = q[2];
        q[2] = t;
    }
}
