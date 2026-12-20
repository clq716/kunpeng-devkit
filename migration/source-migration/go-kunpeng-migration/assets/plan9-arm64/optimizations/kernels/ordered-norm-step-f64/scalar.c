#include "fp-norm-order.h"

/* Ptr-only entry. The caller validates n and incX: incX > 0, no uintptr
 * overflow in n * incX and the final index inside the slice, so only the
 * zero count is checked here. */
double kp_ordered_norm_step_f64(const double *x, uint64_t n, uint64_t incX) {
    if (n == 0) return 0.0;
    return kp_norm_samples(x, (const double *)0, n, incX);
}
