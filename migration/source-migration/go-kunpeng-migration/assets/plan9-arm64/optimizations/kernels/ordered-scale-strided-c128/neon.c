#include "fp-complex-scale.h"

void kp_ordered_scale_strided_c128(double ar, double ai, double *x, int64_t nx, uintptr_t n, uintptr_t dx)
{
    (void)nx;
    kp_scale_complex128(x, n, dx, ar, ai, 0);
}
