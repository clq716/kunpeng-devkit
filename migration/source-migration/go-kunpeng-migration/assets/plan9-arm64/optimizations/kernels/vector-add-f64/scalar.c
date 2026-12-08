#include <stdint.h>

void kp_add_f64_scalar(double *dst, int64_t dlen, const double *a, int64_t alen, const double *b, int64_t blen) {
    int64_t n = dlen < alen ? dlen : alen;
    if (blen < n) n = blen;
    for (int64_t i = 0; i < n; i++) {
        dst[i] = a[i] + b[i];
    }
}
