#include <stdint.h>
#include "elementwise_ops.h"

int32_t ExtremaI32Scalar(const int32_t *a, int64_t n, int64_t want_max, int64_t identity) {
    return kp_extrema_i32_scalar(a, n, want_max, identity, 0);
}
