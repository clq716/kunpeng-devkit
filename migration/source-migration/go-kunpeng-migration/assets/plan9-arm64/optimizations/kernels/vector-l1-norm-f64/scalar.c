#include <stdint.h>

double kp_l1_norm_f64_scalar(const double *src, int64_t n) {
    double acc = 0.0;
    for (int64_t i = 0; i < n; i++) {
        double v = src[i];
        acc += (v < 0.0) ? -v : v;
    }
    return acc;
}
