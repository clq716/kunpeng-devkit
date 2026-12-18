#include "swizzle.h"

void kp_swizzle_br_u8_scalar(uint8_t *p, int64_t n)
{
    if (n <= 0 || (n & 3) != 0) {
        return;
    }
    kp_swap_br_pairs(p, (uint64_t)n);
}
