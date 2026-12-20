#include "fp-complex-scale.h"

void kp_ordered_real_scale_strided_c128(double ar, double *x, int64_t nx, uintptr_t n, uintptr_t dx)
{
    (void)nx;
    kp_scale_complex128(x, n, dx, ar, 0.0, 1);
}
