#include <stdint.h>
#include <arm_neon.h>

void kp_axpy_f32_neon(float *dst, int64_t dlen, const float *x, int64_t xlen, const float *y, int64_t ylen, float alpha) {
    int64_t n = dlen < xlen ? dlen : xlen;
    if (ylen < n) n = ylen;
    float32x4_t va = vdupq_n_f32(alpha);
    int64_t i = 0;
    for (; i + 16 <= n; i += 16) {
        vst1q_f32(dst + i,      vfmaq_f32(vld1q_f32(y + i),      vld1q_f32(x + i),      va));
        vst1q_f32(dst + i + 4,  vfmaq_f32(vld1q_f32(y + i + 4),  vld1q_f32(x + i + 4),  va));
        vst1q_f32(dst + i + 8,  vfmaq_f32(vld1q_f32(y + i + 8),  vld1q_f32(x + i + 8),  va));
        vst1q_f32(dst + i + 12, vfmaq_f32(vld1q_f32(y + i + 12), vld1q_f32(x + i + 12), va));
    }
    for (; i + 4 <= n; i += 4) {
        vst1q_f32(dst + i, vfmaq_f32(vld1q_f32(y + i), vld1q_f32(x + i), va));
    }
    for (; i < n; i++) {
        dst[i] = alpha * x[i] + y[i];
    }
}
