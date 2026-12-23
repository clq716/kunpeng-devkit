#include <stdint.h>
#include "elementwise_ops.h"

kp_bounds_u64 BoundsU64Scalar(const uint64_t *a, int64_t n) {
    return kp_bounds_u64_scalar(a, n);
}
