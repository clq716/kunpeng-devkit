#include <stdint.h>
#include "elementwise_ops.h"

kp_bounds_i32 BoundsI32Scalar(const int32_t *a, int64_t n) {
    return kp_bounds_i32_scalar(a, n);
}
