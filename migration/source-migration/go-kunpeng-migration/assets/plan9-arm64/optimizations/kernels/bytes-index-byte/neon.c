#include <stdint.h>
#include "simd_scan_ops.h"

int64_t IndexByteNEON(const uint8_t *p, int64_t n, uint8_t needle) {
    return kp_find_byte_neon(p, n, needle);
}
