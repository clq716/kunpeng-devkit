#include <stdint.h>
#include <arm_neon.h>

void kp_add_const_f64_neon(double *dst, int64_t dlen, const double *src, int64_t slen, double alpha) {
    int64_t n = dlen < slen ? dlen : slen;
    float64x2_t va = vdupq_n_f64(alpha);
    int64_t i = 0;
    for (; i + 8 <= n; i += 8) {
        vst1q_f64(dst + i,     vaddq_f64(vld1q_f64(src + i),     va));
        vst1q_f64(dst + i + 2, vaddq_f64(vld1q_f64(src + i + 2), va));
        vst1q_f64(dst + i + 4, vaddq_f64(vld1q_f64(src + i + 4), va));
        vst1q_f64(dst + i + 6, vaddq_f64(vld1q_f64(src + i + 6), va));
    }
    for (; i + 2 <= n; i += 2) {
        vst1q_f64(dst + i, vaddq_f64(vld1q_f64(src + i), va));
    }
    for (; i < n; i++) {
        dst[i] = src[i] + alpha;
    }
}
