#include "simd_scan_ops.h"
void ascii_lower_neon(uint8_t *dst, int64_t dlen, const uint8_t *src, int64_t slen) {
    int64_t n = dlen < slen ? dlen : slen;
    kp_ascii_lower_neon(dst, src, n);
}
