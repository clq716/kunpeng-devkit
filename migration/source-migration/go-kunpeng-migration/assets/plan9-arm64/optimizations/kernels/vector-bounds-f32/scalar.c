#include <stdint.h>
#include "elementwise_ops.h"

kp_bounds_f32 BoundsF32Scalar(const float *a, int64_t n) {
    return kp_bounds_f32_scalar(a, n);
}
