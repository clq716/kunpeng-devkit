#include <stdint.h>

double kp_linf_dist_f64_scalar(const double *a, int64_t alen, const double *b, int64_t blen) {
    int64_t n = alen < blen ? alen : blen;
    double best = 0.0;
    for (int64_t i = 0; i < n; i++) {
        double d = a[i] - b[i];
        if (d < 0.0) d = -d;
        if (d > best) best = d;
    }
    return best;
}
