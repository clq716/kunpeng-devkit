#include <stdint.h>
#include <arm_neon.h>

double kp_l1_dist_f64_neon(const double *a, int64_t alen, const double *b, int64_t blen) {
    int64_t n = alen < blen ? alen : blen;
    float64x2_t s0 = vdupq_n_f64(0.0);
    float64x2_t s1 = vdupq_n_f64(0.0);
    float64x2_t s2 = vdupq_n_f64(0.0);
    float64x2_t s3 = vdupq_n_f64(0.0);
    int64_t i = 0;
    for (; i + 8 <= n; i += 8) {
        s0 = vaddq_f64(s0, vabdq_f64(vld1q_f64(a + i),     vld1q_f64(b + i)));
        s1 = vaddq_f64(s1, vabdq_f64(vld1q_f64(a + i + 2), vld1q_f64(b + i + 2)));
        s2 = vaddq_f64(s2, vabdq_f64(vld1q_f64(a + i + 4), vld1q_f64(b + i + 4)));
        s3 = vaddq_f64(s3, vabdq_f64(vld1q_f64(a + i + 6), vld1q_f64(b + i + 6)));
    }
    s0 = vaddq_f64(vaddq_f64(s0, s1), vaddq_f64(s2, s3));
    for (; i + 2 <= n; i += 2) {
        s0 = vaddq_f64(s0, vabdq_f64(vld1q_f64(a + i), vld1q_f64(b + i)));
    }
    double acc = vaddvq_f64(s0);
    for (; i < n; i++) {
        double d = a[i] - b[i];
        acc += (d < 0.0) ? -d : d;
    }
    return acc;
}
