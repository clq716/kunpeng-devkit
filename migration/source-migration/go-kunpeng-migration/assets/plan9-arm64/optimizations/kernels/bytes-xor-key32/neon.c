#include <stdint.h>
#include <arm_neon.h>

void kp_mask_bytes32_neon(uint8_t *dst, int64_t dlen, const uint8_t *src, int64_t slen, uint32_t mask) {
    int64_t n = dlen < slen ? dlen : slen;
    uint8x16_t vk = vreinterpretq_u8_u32(vdupq_n_u32(mask));
    int64_t i = 0;
    for (; i + 64 <= n; i += 64) {
        uint8x16_t v0 = veorq_u8(vld1q_u8(src + i),      vk);
        uint8x16_t v1 = veorq_u8(vld1q_u8(src + i + 16), vk);
        uint8x16_t v2 = veorq_u8(vld1q_u8(src + i + 32), vk);
        uint8x16_t v3 = veorq_u8(vld1q_u8(src + i + 48), vk);
        vst1q_u8(dst + i,      v0);
        vst1q_u8(dst + i + 16, v1);
        vst1q_u8(dst + i + 32, v2);
        vst1q_u8(dst + i + 48, v3);
    }
    for (; i + 16 <= n; i += 16) {
        vst1q_u8(dst + i, veorq_u8(vld1q_u8(src + i), vk));
    }
    for (; i < n; i++) {
        uint8_t kb = (uint8_t)(mask >> ((uint32_t)(i & 3) * 8u));
        dst[i] = src[i] ^ kb;
    }
}
