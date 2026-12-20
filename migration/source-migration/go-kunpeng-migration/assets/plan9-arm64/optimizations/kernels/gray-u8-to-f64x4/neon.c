#include <arm_neon.h>

// A byte may alias any output. Only broadcast within one pixel.
void kp_gray_u8_to_f64x4(double *dst, const uint8_t *src, int64_t n) {
    for (int64_t i = 0; i < n; ++i) {
        const float64x2_t pair = vdupq_n_f64((double)((uint32_t)*src++ * 257u));
        vst1q_f64(dst, pair);
        vst1q_f64(dst + 2, pair);
        dst += 4;
    }
}
