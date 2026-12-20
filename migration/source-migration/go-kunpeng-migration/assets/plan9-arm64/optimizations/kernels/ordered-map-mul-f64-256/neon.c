#include "vector-fp-mul-map/vector-fp-mul-map.h"

void kp_ordered_map_mul_f64_256(double c, const double *x, int64_t n, double *dst, int64_t nd)
{
    (void)nd;
    const uint16_t groups[] = {56, 32, 16, 4};
    kp_mul_grouped_f64(dst, x, n, c, groups, 4, 1, 0);
}
