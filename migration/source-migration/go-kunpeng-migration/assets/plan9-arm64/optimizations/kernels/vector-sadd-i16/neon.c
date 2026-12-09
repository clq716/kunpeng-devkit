#include <stdint.h>
#include <arm_neon.h>

/* In-place element-wise saturating addition of signed 16-bit lanes via the
 * base NEON instruction SQADD (vqaddq_s16), 8 lanes per register, two
 * registers unrolled per iteration. vqaddq_s16 is baseline armv8-a+simd: no
 * feature macro guards are required and the saturating behavior replaces the
 * scalar clamp entirely. n = min(dlen, slen); n = 0 writes nothing. */
void kp_vsadd_i16_neon(int16_t *dst, int64_t dlen, const int16_t *src, int64_t slen) {
    int64_t n = dlen < slen ? dlen : slen;
    int64_t i = 0;
    for (; i + 16 <= n; i += 16) {
        vst1q_s16(dst + i,     vqaddq_s16(vld1q_s16(dst + i),     vld1q_s16(src + i)));
        vst1q_s16(dst + i + 8, vqaddq_s16(vld1q_s16(dst + i + 8), vld1q_s16(src + i + 8)));
    }
    for (; i + 8 <= n; i += 8) {
        vst1q_s16(dst + i, vqaddq_s16(vld1q_s16(dst + i), vld1q_s16(src + i)));
    }
    for (; i < n; i++) {
        int32_t s = (int32_t)dst[i] + (int32_t)src[i];
        dst[i] = (int16_t)(s > 32767 ? 32767 : (s < -32768 ? -32768 : s));
    }
}
