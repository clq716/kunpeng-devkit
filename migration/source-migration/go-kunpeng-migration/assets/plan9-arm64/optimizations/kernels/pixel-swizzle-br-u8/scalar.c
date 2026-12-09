/* pixel-swizzle-br-u8 scalar tier.
 * In-place exchange of bytes 0 and 2 in every 4-byte pixel (BGRA <-> RGBA).
 * A length that is not a multiple of 4 is a no-op, faithful to the source
 * asm sanity check. Bytes 1 and 3 are never modified. */
#include <stdint.h>

void kp_swizzle_br_u8_scalar(uint8_t *p, int64_t n)
{
    if (n <= 0 || (n & 3) != 0) {
        return;
    }
    int64_t pixels = n >> 2;
    for (int64_t i = 0; i < pixels; i++) {
        uint8_t *q = p + 4 * i;
        uint8_t t = q[0];
        q[0] = q[2];
        q[2] = t;
    }
}
