#include "fp-axpy-order.h"

void kp_ordered_axpy_to_f64(double *dst, int64_t nd, double alpha, const double *x, int64_t nx,
        const double *y, int64_t ny)
{
    int64_t n = nx < ny ? nx : ny;
    if (nd < n) n = nd;
    kp_axpy_order(dst, alpha, x, y, n);
}
