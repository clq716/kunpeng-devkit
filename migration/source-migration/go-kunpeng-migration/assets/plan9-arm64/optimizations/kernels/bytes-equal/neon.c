#include <arm_neon.h>
#include <stdint.h>

uint8_t EqualBytesNEON(const uint8_t *a, int64_t alen, const uint8_t *b, int64_t blen) {
    if (alen != blen) return 0;
    if (alen <= 0) return 1;
    int64_t i = 0;
    for (; i + 32 <= alen; i += 32) {
        uint8x16_t d0 = veorq_u8(vld1q_u8(a + i), vld1q_u8(b + i));
        uint8x16_t d1 = veorq_u8(vld1q_u8(a + i + 16), vld1q_u8(b + i + 16));
        if (vmaxvq_u8(vorrq_u8(d0, d1)) != 0) return 0;
    }
    for (; i + 16 <= alen; i += 16) {
        uint8x16_t d = veorq_u8(vld1q_u8(a + i), vld1q_u8(b + i));
        if (vmaxvq_u8(d) != 0) return 0;
    }
    for (; i + 8 <= alen; i += 8) {
        uint64_t va, vb;
        __builtin_memcpy(&va, a + i, 8);
        __builtin_memcpy(&vb, b + i, 8);
        if (va != vb) return 0;
    }
    for (; i < alen; i++) {
        if (a[i] != b[i]) return 0;
    }
    return 1;
}
