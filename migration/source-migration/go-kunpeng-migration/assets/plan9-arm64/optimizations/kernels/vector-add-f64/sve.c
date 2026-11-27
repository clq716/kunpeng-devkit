#include <stdint.h>
#include <arm_sve.h>

void kp_add_f64_sve(double *dst, int64_t dlen, const double *a, int64_t alen, const double *b, int64_t blen) {
    int64_t n = dlen < alen ? dlen : alen;
    if (blen < n) n = blen;
    int64_t i = 0;
    svbool_t pg = svwhilelt_b64_s64(i, n);
    while (svptest_any(svptrue_b64(), pg)) {
        svfloat64_t va = svld1_f64(pg, a + i);
        svfloat64_t vb = svld1_f64(pg, b + i);
        svst1_f64(pg, dst + i, svadd_f64_x(pg, va, vb));
        i += (int64_t)svcntd();
        pg = svwhilelt_b64_s64(i, n);
    }
}
