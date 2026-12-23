#include <stdint.h>
#include "elementwise_ops.h"

kp_bounds_i64 BoundsI64NEON(const int64_t *a, int64_t n) {
    return kp_bounds_i64_neon(a, n);
}
