#include "fp-pair.h"

void kp_inplace_add_constant_f64(double alpha, double *x, int64_t n)
{
    if (n <= 0)
        return;
    int64_t i = 0;
    float64x2_t k = vdupq_n_f64(alpha);
    /* No alias between different elements. Only store a group once we
     * know it has no NaNs. Replay any exceptional suffix in operand order. */
    for (; i <= n - 8; i += 8) {
        float64x2_t a = vaddq_f64(vld1q_f64(x + i), k);
        float64x2_t b = vaddq_f64(vld1q_f64(x + i + 2), k);
        float64x2_t c = vaddq_f64(vld1q_f64(x + i + 4), k);
        float64x2_t d = vaddq_f64(vld1q_f64(x + i + 6), k);
        double high = vmaxvq_f64(vmaxq_f64(vmaxq_f64(a, b), vmaxq_f64(c, d)));
        if (__builtin_expect(high != high, 0))
            break;
        vst1q_f64(x + i, a);
        vst1q_f64(x + i + 2, b);
        vst1q_f64(x + i + 4, c);
        vst1q_f64(x + i + 6, d);
    }
    for (; i < n; ++i)
        x[i] = kp_pair_lane_f64(x[i], alpha, KP_PAIR_ADD);
}
