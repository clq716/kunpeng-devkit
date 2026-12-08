#include <stdint.h>

void kp_mask_bytes32_scalar(uint8_t *dst, int64_t dlen, const uint8_t *src, int64_t slen, uint32_t mask) {
    int64_t n = dlen < slen ? dlen : slen;
    uint64_t mask64 = ((uint64_t)mask << 32) | (uint64_t)mask;
    int64_t i = 0;
    for (; i + 8 <= n; i += 8) {
        uint64_t v;
        __builtin_memcpy(&v, src + i, 8);
        v ^= mask64;
        __builtin_memcpy(dst + i, &v, 8);
    }
    for (; i < n; i++) {
        uint8_t kb = (uint8_t)(mask >> ((uint32_t)(i & 3) * 8u));
        dst[i] = src[i] ^ kb;
    }
}
