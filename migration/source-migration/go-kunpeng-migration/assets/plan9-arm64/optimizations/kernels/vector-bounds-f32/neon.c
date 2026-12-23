#include <stdint.h>
#include "elementwise_ops.h"

kp_bounds_f32 BoundsF32NEON(const float *a, int64_t n) {
    return kp_bounds_f32_neon(a, n);
}
