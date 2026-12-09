#include <stdint.h>
#include <arm_neon.h>

double kp_sum_f64_neon(const double *src, int64_t n) {
    float64x2_t s0 = vdupq_n_f64(0.0);
    float64x2_t s1 = vdupq_n_f64(0.0);
    float64x2_t s2 = vdupq_n_f64(0.0);
    float64x2_t s3 = vdupq_n_f64(0.0);
    int64_t i = 0;
    for (; i + 8 <= n; i += 8) {
        s0 = vaddq_f64(s0, vld1q_f64(src + i));
        s1 = vaddq_f64(s1, vld1q_f64(src + i + 2));
        s2 = vaddq_f64(s2, vld1q_f64(src + i + 4));
        s3 = vaddq_f64(s3, vld1q_f64(src + i + 6));
    }
    s0 = vaddq_f64(vaddq_f64(s0, s1), vaddq_f64(s2, s3));
    for (; i + 2 <= n; i += 2) {
        s0 = vaddq_f64(s0, vld1q_f64(src + i));
    }
    double acc = vaddvq_f64(s0);
    for (; i < n; i++) {
        acc += src[i];
    }
    return acc;
}
