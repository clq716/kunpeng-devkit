#include <stdint.h>
#include "crypto_storage_ops.h"

void GF256MulXorScalar(
    uint8_t *dst, int64_t dlen, const uint8_t *src, int64_t slen,
    const uint8_t *tbl_lo, const uint8_t *tbl_hi
) {
    int64_t n = (dlen < slen) ? dlen : slen;
    kp_gf256_mul_xor_scalar(dst, src, n, tbl_lo, tbl_hi);
}
