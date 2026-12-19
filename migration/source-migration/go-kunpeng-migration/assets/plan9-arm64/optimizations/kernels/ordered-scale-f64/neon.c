#include "vector-fp-mul-map.h"

void kp_ordered_scale_f64(double alpha, double *x, int64_t n)
{
    const uint16_t groups[] = {8, 2};
    kp_mul_grouped_f64(x, x, n, alpha, groups, 2, 0, 0);
}
