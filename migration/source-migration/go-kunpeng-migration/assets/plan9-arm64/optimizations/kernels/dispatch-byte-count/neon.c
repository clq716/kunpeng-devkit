#include "simd_scan_ops.h"

int64_t kp_dispatch_byte_count(const uint8_t *data, int64_t n, uint8_t value)
{
    return kp_count_byte_neon(data, n, value);
}
