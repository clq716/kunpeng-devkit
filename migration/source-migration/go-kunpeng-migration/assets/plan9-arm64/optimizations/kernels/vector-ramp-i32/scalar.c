/* vector-ramp-i32 scalar tier.
 * dst[i] = base + i for every element, 32-bit wraparound exactly as Go
 * (the source asm computes with 32-bit adds). */
#include <stdint.h>

void kp_ramp_i32_scalar(int32_t *dst, int64_t n, int32_t base)
{
    uint32_t b = (uint32_t)base;
    for (int64_t i = 0; i < n; i++) {
        dst[i] = (int32_t)(b + (uint32_t)i);
    }
}
