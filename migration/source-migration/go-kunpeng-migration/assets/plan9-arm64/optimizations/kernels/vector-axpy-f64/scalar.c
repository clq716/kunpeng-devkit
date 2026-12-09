#include <stdint.h>

void kp_axpy_f64_scalar(double *dst, int64_t dlen, const double *x, int64_t xlen, const double *y, int64_t ylen, double alpha) {
    int64_t n = dlen < xlen ? dlen : xlen;
    if (ylen < n) n = ylen;
    for (int64_t i = 0; i < n; i++) {
        dst[i] = alpha * x[i] + y[i];
    }
}
