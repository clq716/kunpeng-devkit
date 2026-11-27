#include "codec_ops.h"
void bswap32_sve(uint32_t *dst, int64_t dlen, const uint32_t *src, int64_t slen) {
    int64_t n = dlen < slen ? dlen : slen;
    kp_bswap32_sve(dst, src, n);
}
