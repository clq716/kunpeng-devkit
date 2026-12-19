#include "fp-dot-order.h"

double kp_ordered_dot_f64(const double *x, int64_t n, const double *y, int64_t ny)
{
    (void)ny;
    double r = kp_dot_order(x, n, y, 0);
    if (__builtin_expect(__builtin_isnan(r), 0))
        return kp_dot_order(x, n, y, 1);
    return r;
}
