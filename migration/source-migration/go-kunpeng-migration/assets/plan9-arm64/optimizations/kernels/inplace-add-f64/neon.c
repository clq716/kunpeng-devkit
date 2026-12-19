#include "ordered_f64.h"

void kp_inplace_add_f64(double *dst, int64_t n, const double *src, int64_t m)
{
    kp_ordered_pair(dst, src, dst, n < m ? n : m, KP_PAIR_ADD);
}
