#include <stdint.h>
#include "numeric_ops.h"

double L2SqF64Scalar(const double *a, int64_t alen, const double *b, int64_t blen) {
    int64_t n = (alen < blen) ? alen : blen;
    return kp_l2_sq_f64_scalar(a, b, n);
}
