#include "fp-reduce-order.h"

/* Group j keeps low lane x[(i+j)*inc] and high lane x[(i+4+j)*inc].
 * Only dereference k below n; unsigned index math stays inside the
 * caller-proven bound. */
static inline __attribute__((always_inline)) double kp_abs_sum_stride(
        const double *x, uintptr_t n, uintptr_t inc, int replay)
{
    float64x2_t r[4] = {0};
    uintptr_t k = 0;
    for (; n - k >= 8; k += 8) {
        float64x2_t a = {x[k * inc], x[(k + 4) * inc]};
        float64x2_t b = {x[(k + 1) * inc], x[(k + 5) * inc]};
        float64x2_t c = {x[(k + 2) * inc], x[(k + 6) * inc]};
        float64x2_t d = {x[(k + 3) * inc], x[(k + 7) * inc]};
        r[0] = kp_sum_pair(r[0], a, 1, replay);
        r[1] = kp_sum_pair(r[1], b, 1, replay);
        r[2] = kp_sum_pair(r[2], c, 1, replay);
        r[3] = kp_sum_pair(r[3], d, 1, replay);
    }
    double sum = kp_abs_fold(r, replay);
    for (; k < n; ++k)
        sum = kp_sum_step(sum, x[k * inc], 1, replay);
    return sum;
}

double kp_ordered_abs_sum_strided_f64(const double *x, int64_t n, int64_t incX)
{
    uintptr_t un = (uintptr_t)n;
    uintptr_t inc = (uintptr_t)incX;
    double sum = kp_abs_sum_stride(x, un, inc, 0);
    if (__builtin_expect(!__builtin_isfinite(sum), 0))
        return kp_abs_sum_stride(x, un, inc, 1);
    return sum;
}
