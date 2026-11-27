#include <stdint.h>
#include "codec_ops.h"

void Bswap64NEON(uint64_t *dst, int64_t dlen, const uint64_t *src, int64_t slen) {
    int64_t n = dlen < slen ? dlen : slen;
    kp_bswap64_neon(dst, src, n);
}
