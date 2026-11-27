#include <arm_sve.h>
#include <stdint.h>
uint64_t u64_sum_sve(const uint64_t *a, int64_t n) {
    if (n <= 0) return 0;
    svuint64_t acc = svdup_u64(0);
    uint64_t i = 0, un = (uint64_t)n;
    svbool_t pg = svwhilelt_b64(i, un);
    while (svptest_any(svptrue_b64(), pg)) {
        acc = svadd_u64_m(pg, acc, svld1_u64(pg, a + i));
        i += svcntd();
        pg = svwhilelt_b64(i, un);
    }
    return svaddv_u64(svptrue_b64(), acc);
}
