#include <stdint.h>
#include "simd_scan_ops.h"

uint8_t IsASCIIPrintableScalar(const uint8_t *p, int64_t n) {
    return kp_ascii_printable_scalar(p, n) != 0 ? 1 : 0;
}
