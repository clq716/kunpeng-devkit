#include "fp-reduce-order.h"

double kp_ordered_sum_f64(const double *x, int64_t n)
{
    double sum = kp_sum_order(x, n, 0, 0);
    if (__builtin_expect(!__builtin_isfinite(sum), 0))
        return kp_sum_order(x, n, 0, 1);
    return sum;
}
