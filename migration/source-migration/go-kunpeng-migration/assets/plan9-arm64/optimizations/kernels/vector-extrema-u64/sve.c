#include <stdint.h>
#include "elementwise_ops.h"

uint64_t ExtremaU64SVE(const uint64_t *a, int64_t n, int64_t want_max, int64_t identity) {
    return kp_extrema_u64_sve(a, n, want_max, identity, 0);
}
