#include <stdint.h>

void kp_axpy_f32_scalar(float *dst, int64_t dlen, const float *x, int64_t xlen, const float *y, int64_t ylen, float alpha) {
    int64_t n = dlen < xlen ? dlen : xlen;
    if (ylen < n) n = ylen;
    for (int64_t i = 0; i < n; i++) {
        dst[i] = alpha * x[i] + y[i];
    }
}
