#include "fp-axpy-order.h"

void kp_ordered_axpy_f64(double alpha, const double *x, int64_t nx, double *y, int64_t ny)
{
    int64_t n = nx < ny ? nx : ny;
    kp_axpy_order(y, alpha, x, y, n);
}
