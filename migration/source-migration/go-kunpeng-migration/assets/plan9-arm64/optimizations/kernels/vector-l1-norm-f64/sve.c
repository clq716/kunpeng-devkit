#include <stdint.h>
#include <arm_sve.h>

double kp_l1_norm_f64_sve(const double *src, int64_t n) {
    svbool_t pt = svptrue_b64();
    int64_t vl = (int64_t)svcntd();
    svfloat64_t a0 = svdup_f64(0.0);
    svfloat64_t a1 = svdup_f64(0.0);
    int64_t i = 0;
    for (; i + 2 * vl <= n; i += 2 * vl) {
        a0 = svadd_f64_x(pt, a0, svabs_f64_x(pt, svld1_f64(pt, src + i)));
        a1 = svadd_f64_x(pt, a1, svabs_f64_x(pt, svld1_f64(pt, src + i + vl)));
    }
    a0 = svadd_f64_x(pt, a0, a1);
    while (i < n) {
        svbool_t pg = svwhilelt_b64_s64(i, n);
        a0 = svadd_f64_m(pg, a0, svabs_f64_x(pg, svld1_f64(pg, src + i)));
        i += vl;
    }
    return svaddv_f64(pt, a0);
}
