#include <stdint.h>
#include <arm_sve.h>

void kp_axpy_f64_sve(double *dst, int64_t dlen, const double *x, int64_t xlen, const double *y, int64_t ylen, double alpha) {
    int64_t n = dlen < xlen ? dlen : xlen;
    if (ylen < n) n = ylen;
    svfloat64_t va = svdup_f64(alpha);
    int64_t i = 0;
    svbool_t pg = svwhilelt_b64_s64(i, n);
    while (svptest_any(svptrue_b64(), pg)) {
        svfloat64_t vx = svld1_f64(pg, x + i);
        svfloat64_t vy = svld1_f64(pg, y + i);
        svst1_f64(pg, dst + i, svmla_f64_x(pg, vy, vx, va));
        i += (int64_t)svcntd();
        pg = svwhilelt_b64_s64(i, n);
    }
}
