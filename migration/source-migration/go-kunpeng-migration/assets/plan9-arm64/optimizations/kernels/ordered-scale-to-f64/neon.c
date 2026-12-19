#include "vector-fp-mul-map.h"

void kp_ordered_scale_to_f64(double *dst, int64_t dst_len, double alpha, const double *x, int64_t n)
{
    (void)dst_len;
    const uint16_t groups[] = {8, 2};
    kp_mul_grouped_f64(dst, x, n, alpha, groups, 2, 0, 0);
}
