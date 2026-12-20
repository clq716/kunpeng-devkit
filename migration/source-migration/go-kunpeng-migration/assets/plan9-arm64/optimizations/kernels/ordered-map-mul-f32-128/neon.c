#include "vector-fp-mul-map/vector-fp-mul-map.h"

void kp_ordered_map_mul_f32_128(float c, const float *x, int64_t n, float *dst, int64_t nd)
{
    (void)nd;
    const uint16_t groups[] = {56, 32, 16, 4};
    kp_mul_grouped_f32(dst, x, n, c, groups, 4, 0, 0);
}
