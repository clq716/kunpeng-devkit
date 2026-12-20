#include "../inplace-add-f64/ordered_f64.h"

int64_t kp_ordered_divide_to_f64(double *dst, int64_t nd, const double *x, int64_t nx,
        const double *y, int64_t ny)
{
    int64_t n = nd < nx ? nd : nx;
    if (ny < n)
        n = ny;
    kp_ordered_pair(dst, x, y, n, KP_PAIR_DIV);
    return n;
}
