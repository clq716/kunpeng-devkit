#include <stdint.h>
#include <arm_neon.h>

void kp_add_f64_neon(double *dst, int64_t dlen, const double *a, int64_t alen, const double *b, int64_t blen) {
    int64_t n = dlen < alen ? dlen : alen;
    if (blen < n) n = blen;
    int64_t i = 0;
    for (; i + 8 <= n; i += 8) {
        float64x2_t a0 = vld1q_f64(a + i);
        float64x2_t a1 = vld1q_f64(a + i + 2);
        float64x2_t a2 = vld1q_f64(a + i + 4);
        float64x2_t a3 = vld1q_f64(a + i + 6);
        float64x2_t b0 = vld1q_f64(b + i);
        float64x2_t b1 = vld1q_f64(b + i + 2);
        float64x2_t b2 = vld1q_f64(b + i + 4);
        float64x2_t b3 = vld1q_f64(b + i + 6);
        vst1q_f64(dst + i, vaddq_f64(a0, b0));
        vst1q_f64(dst + i + 2, vaddq_f64(a1, b1));
        vst1q_f64(dst + i + 4, vaddq_f64(a2, b2));
        vst1q_f64(dst + i + 6, vaddq_f64(a3, b3));
    }
    for (; i + 2 <= n; i += 2) {
        vst1q_f64(dst + i, vaddq_f64(vld1q_f64(a + i), vld1q_f64(b + i)));
    }
    for (; i < n; i++) {
        dst[i] = a[i] + b[i];
    }
}
