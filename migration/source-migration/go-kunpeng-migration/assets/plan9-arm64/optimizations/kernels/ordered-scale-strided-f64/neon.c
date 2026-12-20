#include "fp-scale-strided.h"

void kp_ordered_scale_strided_f64(double alpha, double *x, int64_t nx, uintptr_t n, uintptr_t dx)
{
    (void)nx;
    kp_scale_strided(x, dx, alpha, x, n, dx);
}
