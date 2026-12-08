#include <stdint.h>
#include <arm_neon.h>

void kp_axpy_f64_neon(double *dst, int64_t dlen, const double *x, int64_t xlen, const double *y, int64_t ylen, double alpha) {
    int64_t n = dlen < xlen ? dlen : xlen;
    if (ylen < n) n = ylen;
    float64x2_t va = vdupq_n_f64(alpha);
    int64_t i = 0;
    for (; i + 8 <= n; i += 8) {
        vst1q_f64(dst + i,     vfmaq_f64(vld1q_f64(y + i),     vld1q_f64(x + i),     va));
        vst1q_f64(dst + i + 2, vfmaq_f64(vld1q_f64(y + i + 2), vld1q_f64(x + i + 2), va));
        vst1q_f64(dst + i + 4, vfmaq_f64(vld1q_f64(y + i + 4), vld1q_f64(x + i + 4), va));
        vst1q_f64(dst + i + 6, vfmaq_f64(vld1q_f64(y + i + 6), vld1q_f64(x + i + 6), va));
    }
    for (; i + 2 <= n; i += 2) {
        vst1q_f64(dst + i, vfmaq_f64(vld1q_f64(y + i), vld1q_f64(x + i), va));
    }
    for (; i < n; i++) {
        dst[i] = alpha * x[i] + y[i];
    }
}
