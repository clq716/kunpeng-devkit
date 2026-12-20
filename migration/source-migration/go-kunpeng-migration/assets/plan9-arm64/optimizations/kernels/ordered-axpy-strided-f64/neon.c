#include "fp-axpy-strided.h"

void kp_ordered_axpy_strided_f64(double alpha, const double *x, int64_t nx, double *y, int64_t ny,
        uintptr_t n, uintptr_t dx, uintptr_t dy, uintptr_t ix, uintptr_t iy)
{
    (void)nx;
    (void)ny;
    kp_axpy_strided(y, dy, iy, alpha, x, y, n, dx, dy, ix, iy);
}
