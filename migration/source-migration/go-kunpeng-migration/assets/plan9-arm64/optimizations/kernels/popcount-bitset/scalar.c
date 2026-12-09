#include "simd_scan_ops.h"
uint64_t popcount_bytes_scalar(const uint8_t *p, int64_t n) {
    return kp_popcount_scalar(p, n);
}
