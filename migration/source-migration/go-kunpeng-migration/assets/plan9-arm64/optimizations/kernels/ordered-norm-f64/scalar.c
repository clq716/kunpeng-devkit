#include "fp-norm-order.h"

double kp_ordered_norm_f64(const double *x, int64_t nx) {
    if (nx <= 0) return 0.0;
    return kp_norm_samples(x, (const double *)0, (uint64_t)nx, 1);
}
