#include "fp-prefix-f64.h"

int64_t kp_ordered_prefix_mul_f64(double *dst, int64_t nd, const double *s, int64_t ns)
{
    return kp_prefix_mul_f64(dst, nd, s, ns);
}
