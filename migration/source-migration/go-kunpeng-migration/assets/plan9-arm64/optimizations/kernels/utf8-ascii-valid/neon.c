#include <arm_neon.h>
#include <stdint.h>
uint8_t utf8_ascii_valid_neon(const uint8_t *p, int64_t n) {
    int64_t i = 0;
    uint8x16_t acc = vdupq_n_u8(0);
    for (; i + 32 <= n; i += 32) {
        acc = vorrq_u8(acc, vorrq_u8(vld1q_u8(p + i), vld1q_u8(p + i + 16)));
    }
    for (; i + 16 <= n; i += 16) {
        acc = vorrq_u8(acc, vld1q_u8(p + i));
    }
    if (vmaxvq_u8(acc) >= 0x80) return 0;
    for (; i < n; i++) {
        if (p[i] & 0x80) return 0;
    }
    return 1;
}
