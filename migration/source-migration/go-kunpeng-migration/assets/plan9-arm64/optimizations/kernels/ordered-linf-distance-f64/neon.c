#include "fp-distance-order.h"

double kp_ordered_linf_distance_f64(const double *s, int64_t n, const double *t, int64_t m)
{
    return kp_distance_order(s, t, n < m ? n : m, 1);
}
