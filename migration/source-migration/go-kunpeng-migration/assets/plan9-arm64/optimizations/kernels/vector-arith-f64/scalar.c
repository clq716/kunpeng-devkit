#include <stdint.h>
#include "elementwise_ops.h"

void ArithF64Scalar(double *dst, int64_t dlen, const double *a, int64_t alen, const double *b, int64_t blen, int64_t op) {
    int64_t n = dlen < alen ? dlen : alen;
    if (blen < n) n = blen;
    kp_arith_f64_scalar(dst, a, b, n, op);
}
