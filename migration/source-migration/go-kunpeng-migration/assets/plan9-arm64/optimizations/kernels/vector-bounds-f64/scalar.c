#include <stdint.h>
#include "elementwise_ops.h"

kp_bounds_f64 BoundsF64Scalar(const double *a, int64_t n) {
    return kp_bounds_f64_scalar(a, n);
}
