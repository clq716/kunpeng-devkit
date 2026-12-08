#include <stdint.h>

double kp_sum_f64_scalar(const double *src, int64_t n) {
    double acc = 0.0;
    for (int64_t i = 0; i < n; i++) {
        acc += src[i];
    }
    return acc;
}
