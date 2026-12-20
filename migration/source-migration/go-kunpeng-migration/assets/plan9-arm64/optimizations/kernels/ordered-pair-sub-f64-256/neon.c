#include "vector-fp-sub-pair/vector-fp-sub-pair.h"

void kp_ordered_pair_sub_f64_256(const double *x, int64_t n, const double *y, int64_t ny,
        double *dst, int64_t nd)
{
    (void)ny;
    (void)nd;
    double scratch[56];
    uint16_t groups[] = {64, 4};
    int64_t prefix = 0;
    kp_sub_pair_f64(dst, x, y, n, prefix, groups, 2, scratch);
}
