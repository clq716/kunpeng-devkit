#include <stdint.h>
#include <arm_neon.h>

double kp_linf_dist_f64_neon(const double *a, int64_t alen, const double *b, int64_t blen) {
    int64_t n = alen < blen ? alen : blen;
    float64x2_t m0 = vdupq_n_f64(0.0);
    float64x2_t m1 = vdupq_n_f64(0.0);
    float64x2_t m2 = vdupq_n_f64(0.0);
    float64x2_t m3 = vdupq_n_f64(0.0);
    int64_t i = 0;
    for (; i + 8 <= n; i += 8) {
        m0 = vmaxq_f64(m0, vabdq_f64(vld1q_f64(a + i),     vld1q_f64(b + i)));
        m1 = vmaxq_f64(m1, vabdq_f64(vld1q_f64(a + i + 2), vld1q_f64(b + i + 2)));
        m2 = vmaxq_f64(m2, vabdq_f64(vld1q_f64(a + i + 4), vld1q_f64(b + i + 4)));
        m3 = vmaxq_f64(m3, vabdq_f64(vld1q_f64(a + i + 6), vld1q_f64(b + i + 6)));
    }
    m0 = vmaxq_f64(vmaxq_f64(m0, m1), vmaxq_f64(m2, m3));
    for (; i + 2 <= n; i += 2) {
        m0 = vmaxq_f64(m0, vabdq_f64(vld1q_f64(a + i), vld1q_f64(b + i)));
    }
    double best = vmaxvq_f64(m0);
    for (; i < n; i++) {
        double d = a[i] - b[i];
        if (d < 0.0) d = -d;
        if (d > best) best = d;
    }
    return best;
}
