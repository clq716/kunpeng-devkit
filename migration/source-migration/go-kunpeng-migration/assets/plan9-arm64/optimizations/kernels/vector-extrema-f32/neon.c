#include <stdint.h>
#include "elementwise_ops.h"

float ExtremaF32NEON(const float *a, int64_t n, int64_t want_max, int64_t identity, int64_t propagate_nan) {
    return kp_extrema_f32_neon(a, n, want_max, identity, propagate_nan);
}
