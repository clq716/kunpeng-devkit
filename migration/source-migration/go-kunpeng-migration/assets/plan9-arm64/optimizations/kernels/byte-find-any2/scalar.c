#include "simd_scan_ops.h"
int64_t find_any2_scalar(const uint8_t *p, int64_t n, uint8_t c0, uint8_t c1) {
    return kp_find_any2_scalar(p, n, c0, c1);
}
