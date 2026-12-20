#include "fp-norm-order.h"

/* Classify the rounded differences over the shorter count. */
double kp_ordered_norm_distance_f64(const double *x, int64_t nx, const double *y, int64_t ny) {
    int64_t n = nx;
    if (ny < n) n = ny;
    if (n <= 0) return 0.0;
    return kp_norm_samples(x, y, (uint64_t)n, 1);
}
