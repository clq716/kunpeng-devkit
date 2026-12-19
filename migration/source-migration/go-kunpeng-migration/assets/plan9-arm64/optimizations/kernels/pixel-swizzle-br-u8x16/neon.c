#include "swizzle.h"

/* Whole-entry tier: the buffer is accessed only in complete 16-byte
 * blocks, and any other length performs no access at all. The length
 * guard and the table shuffle live in kp_swap_br_blocks16. */
void kp_swizzle_br_u8x16_neon(uint8_t *p, int64_t n)
{
    kp_swap_br_blocks16(p, n);
}
