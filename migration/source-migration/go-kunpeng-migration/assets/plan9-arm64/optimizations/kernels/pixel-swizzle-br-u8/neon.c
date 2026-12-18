#include "swizzle.h"

/* Only for sources that permit full-width stores in the vector prefix. */
void kp_swizzle_br_u8_neon(uint8_t *p, int64_t n)
{
    if (n <= 0 || (n & 3) != 0) {
        return;
    }
    int64_t prefix = n & ~INT64_C(15);
    kp_swap_br_blocks16(p, prefix);
    kp_swap_br_pairs(p + prefix, (uint64_t)(n - prefix));
}
