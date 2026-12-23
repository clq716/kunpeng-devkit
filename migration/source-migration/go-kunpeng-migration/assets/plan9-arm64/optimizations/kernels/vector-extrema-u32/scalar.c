#include <stdint.h>
#include "elementwise_ops.h"

uint32_t ExtremaU32Scalar(const uint32_t *a, int64_t n, int64_t want_max, int64_t identity) {
    return kp_extrema_u32_scalar(a, n, want_max, identity, 0);
}
