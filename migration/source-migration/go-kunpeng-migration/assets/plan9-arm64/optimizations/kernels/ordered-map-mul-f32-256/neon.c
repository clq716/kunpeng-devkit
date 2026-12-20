#include "vector-fp-mul-map/vector-fp-mul-map.h"

void kp_ordered_map_mul_f32_256(float c, const float *x, int64_t n, float *dst, int64_t nd)
{
    (void)nd;
    const uint16_t groups[] = {112, 64, 32, 8};
    kp_mul_grouped_f32(dst, x, n, c, groups, 4, 1, 0);
}
