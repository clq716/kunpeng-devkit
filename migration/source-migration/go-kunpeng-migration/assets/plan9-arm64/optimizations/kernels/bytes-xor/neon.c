#include <arm_neon.h>
#include <stdint.h>
void bytes_xor_neon(uint8_t *dst, int64_t dlen, const uint8_t *a, int64_t alen, const uint8_t *b, int64_t blen) {
    int64_t n = dlen < alen ? dlen : alen;
    if (blen < n) n = blen;
    int64_t i = 0;
    for (; i + 32 <= n; i += 32) {
        uint8x16_t r0 = veorq_u8(vld1q_u8(a + i), vld1q_u8(b + i));
        uint8x16_t r1 = veorq_u8(vld1q_u8(a + i + 16), vld1q_u8(b + i + 16));
        vst1q_u8(dst + i, r0);
        vst1q_u8(dst + i + 16, r1);
    }
    for (; i + 16 <= n; i += 16) {
        vst1q_u8(dst + i, veorq_u8(vld1q_u8(a + i), vld1q_u8(b + i)));
    }
    for (; i < n; i++) dst[i] = a[i] ^ b[i];
}
