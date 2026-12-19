#include "ordered_f64.h"

void kp_inplace_divide_f64(double *dst, int64_t n, const double *src, int64_t m)
{
    kp_ordered_pair(dst, dst, src, n < m ? n : m, KP_PAIR_DIV);
}
