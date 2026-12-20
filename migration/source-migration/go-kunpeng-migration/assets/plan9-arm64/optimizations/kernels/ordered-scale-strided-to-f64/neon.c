#include "fp-scale-strided.h"

void kp_ordered_scale_strided_to_f64(double *dst, int64_t nd, uintptr_t dd, double alpha,
        const double *x, int64_t nx, uintptr_t n, uintptr_t dx)
{
    (void)nd;
    (void)nx;
    kp_scale_strided(dst, dd, alpha, x, n, dx);
}
