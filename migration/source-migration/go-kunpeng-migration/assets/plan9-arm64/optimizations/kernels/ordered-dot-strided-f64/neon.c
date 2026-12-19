#include "fp-dot-order.h"

double kp_ordered_dot_strided_f64(const double *x, int64_t nx, const double *y, int64_t ny, uintptr_t n,
        uintptr_t dx, uintptr_t dy, uintptr_t ix, uintptr_t iy)
{
    (void)nx;
    (void)ny;
    double r = kp_dot_stride(x, y, n, dx, dy, ix, iy, 0);
    if (__builtin_expect(__builtin_isnan(r), 0))
        return kp_dot_stride(x, y, n, dx, dy, ix, iy, 1);
    return r;
}
