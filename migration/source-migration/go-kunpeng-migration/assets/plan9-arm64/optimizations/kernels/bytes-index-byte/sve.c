#include <stdint.h>
#include "simd_scan_ops.h"

int64_t IndexByteSVE(const uint8_t *p, int64_t n, uint8_t needle) {
    return kp_find_byte_sve(p, n, needle);
}
