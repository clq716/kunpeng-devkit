#include <stdint.h>

int64_t HexEncodeScalar(uint8_t *dst, int64_t dlen, const uint8_t *src, int64_t slen) {
    static const uint8_t tbl[16] = {
        '0', '1', '2', '3', '4', '5', '6', '7',
        '8', '9', 'a', 'b', 'c', 'd', 'e', 'f'
    };
    int64_t max_n = dlen > 0 ? (dlen >> 1) : 0;
    int64_t n = slen < max_n ? slen : max_n;
    if (n <= 0) return 0;
    for (int64_t i = 0; i < n; i++) {
        uint8_t b = src[i];
        dst[(i << 1)] = tbl[b >> 4];
        dst[(i << 1) + 1] = tbl[b & 0x0fu];
    }
    return n << 1;
}
