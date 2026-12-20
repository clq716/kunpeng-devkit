#include "fp-complex-scale.h"

void kp_ordered_real_scale_c128(double ar, double *x, int64_t nx)
{
    kp_scale_complex128(x, (uintptr_t)nx, 1, ar, 0.0, 1);
}
