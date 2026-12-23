#include <stdint.h>
#include "elementwise_ops.h"

void AndNotBytesScalar(uint8_t *dst, int64_t dlen, const uint8_t *a, int64_t alen, const uint8_t *b, int64_t blen) {
    int64_t n = dlen < alen ? dlen : alen;
    if (blen < n) n = blen;
    kp_logic_bytes_scalar(dst, a, b, n, KP_LOGIC_ANDNOT);
}
