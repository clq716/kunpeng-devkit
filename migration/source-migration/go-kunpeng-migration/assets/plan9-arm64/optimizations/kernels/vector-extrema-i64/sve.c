#include <stdint.h>
#include "elementwise_ops.h"

int64_t ExtremaI64SVE(const int64_t *a, int64_t n, int64_t want_max, int64_t identity) {
    return kp_extrema_i64_sve(a, n, want_max, identity, 0);
}
