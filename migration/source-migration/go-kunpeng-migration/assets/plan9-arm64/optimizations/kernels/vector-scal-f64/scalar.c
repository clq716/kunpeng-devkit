#include <stdint.h>

void kp_scal_f64_scalar(double *dst, int64_t dlen, const double *src, int64_t slen, double alpha) {
    int64_t n = dlen < slen ? dlen : slen;
    for (int64_t i = 0; i < n; i++) {
        dst[i] = alpha * src[i];
    }
}
