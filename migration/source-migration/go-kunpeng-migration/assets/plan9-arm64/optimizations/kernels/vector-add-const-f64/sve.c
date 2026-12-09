#include <stdint.h>
#include <arm_sve.h>

void kp_add_const_f64_sve(double *dst, int64_t dlen, const double *src, int64_t slen, double alpha) {
    int64_t n = dlen < slen ? dlen : slen;
    svfloat64_t va = svdup_f64(alpha);
    int64_t i = 0;
    svbool_t pg = svwhilelt_b64_s64(i, n);
    while (svptest_any(svptrue_b64(), pg)) {
        svst1_f64(pg, dst + i, svadd_f64_x(pg, svld1_f64(pg, src + i), va));
        i += (int64_t)svcntd();
        pg = svwhilelt_b64_s64(i, n);
    }
}
