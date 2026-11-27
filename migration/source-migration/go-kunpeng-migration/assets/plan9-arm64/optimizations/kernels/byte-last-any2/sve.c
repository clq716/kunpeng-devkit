#include <stdint.h>
#include "simd_scan_ops.h"

int64_t LastAny2SVE(const uint8_t *p, int64_t n, uint8_t c0, uint8_t c1) {
    return kp_last_any2_sve(p, n, c0, c1);
}
