#include "codec_ops.h"
void bswap32_scalar(uint32_t *dst, int64_t dlen, const uint32_t *src, int64_t slen) {
    int64_t n = dlen < slen ? dlen : slen;
    kp_bswap32_scalar(dst, src, n);
}
