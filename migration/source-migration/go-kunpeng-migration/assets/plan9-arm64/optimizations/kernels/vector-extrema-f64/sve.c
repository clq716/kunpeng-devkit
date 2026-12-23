#include <stdint.h>
#include "elementwise_ops.h"

double ExtremaF64SVE(const double *a, int64_t n, int64_t want_max, int64_t identity, int64_t propagate_nan) {
    return kp_extrema_f64_sve(a, n, want_max, identity, propagate_nan);
}
