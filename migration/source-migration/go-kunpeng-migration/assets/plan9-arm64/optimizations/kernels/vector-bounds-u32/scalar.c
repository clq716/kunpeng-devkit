#include <stdint.h>
#include "elementwise_ops.h"

kp_bounds_u32 BoundsU32Scalar(const uint32_t *a, int64_t n) {
    return kp_bounds_u32_scalar(a, n);
}
