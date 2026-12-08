#include <arm_neon.h>
#include <stdint.h>

int64_t HexEncodeNEON(uint8_t *dst, int64_t dlen, const uint8_t *src, int64_t slen) {
    static const uint8_t tbl[16] = {
        '0', '1', '2', '3', '4', '5', '6', '7',
        '8', '9', 'a', 'b', 'c', 'd', 'e', 'f'
    };
    int64_t max_n = dlen > 0 ? (dlen >> 1) : 0;
    int64_t n = slen < max_n ? slen : max_n;
    if (n <= 0) return 0;
    uint8x16_t lut = vld1q_u8(tbl);
    uint8x16_t mask0f = vdupq_n_u8(0x0fu);
    int64_t i = 0;
    for (; i + 16 <= n; i += 16) {
        uint8x16_t v = vld1q_u8(src + i);
        uint8x16_t hi = vqtbl1q_u8(lut, vshrq_n_u8(v, 4));
        uint8x16_t lo = vqtbl1q_u8(lut, vandq_u8(v, mask0f));
        uint8x16x2_t pair = {{hi, lo}};
        vst2q_u8(dst + (i << 1), pair);
    }
    for (; i < n; i++) {
        uint8_t b = src[i];
        dst[(i << 1)] = tbl[b >> 4];
        dst[(i << 1) + 1] = tbl[b & 0x0fu];
    }
    return n << 1;
}
