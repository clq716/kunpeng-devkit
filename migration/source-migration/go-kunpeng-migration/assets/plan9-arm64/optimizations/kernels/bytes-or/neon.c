#include <stdint.h>
#include "numeric_ops.h"

void OrBytesNEON(uint8_t *dst, int64_t dlen, const uint8_t *a, int64_t alen, const uint8_t *b, int64_t blen) {
    int64_t n = dlen < alen ? dlen : alen;
    if (blen < n) n = blen;
    kp_bytes_or_neon(dst, a, b, n);
}
