#include "simd_scan_ops.h"
int64_t compress_filter_scalar(uint8_t *dst, int64_t dlen, const uint8_t *src, int64_t slen, uint8_t drop) {
    int64_t n = dlen < slen ? dlen : slen;
    return kp_compress_filter_eq_scalar(dst, src, n, drop);
}
