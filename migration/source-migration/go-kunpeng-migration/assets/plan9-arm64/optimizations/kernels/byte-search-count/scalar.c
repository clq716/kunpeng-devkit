#include "simd_scan_ops.h"
int64_t count_byte_scalar(const uint8_t *p, int64_t n, uint8_t needle) {
    return kp_count_byte_scalar(p, n, needle);
}
