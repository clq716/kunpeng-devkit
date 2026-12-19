#include "array_xor3.h"

void kp_xor3_update_u64x128(uint8_t *dst, const uint8_t *x, const uint8_t *y, const uint8_t *z)
{
    kp_array_xor3(dst, x, y, z, 1);
}
