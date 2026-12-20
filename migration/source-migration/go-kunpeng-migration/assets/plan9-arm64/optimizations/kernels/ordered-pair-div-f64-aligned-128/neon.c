#include "vector-fp-div-pair/vector-fp-div-pair.h"

void kp_ordered_pair_div_f64_aligned_128(const double *x, int64_t n, const double *y, int64_t ny,
        double *dst, int64_t nd)
{
    (void)ny;
    (void)nd;
    double scratch[24];
    uint16_t groups[] = {32, 2};
    int64_t prefix = ((uintptr_t)0 - (uintptr_t)y) % 16 / sizeof(*y);
    kp_div_pair_f64(dst, x, y, n, prefix, groups, 2, scratch);
}
