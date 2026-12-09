#include <arm_sve.h>
#include <stdint.h>

uint8_t EqualBytesSVE(const uint8_t *a, int64_t alen, const uint8_t *b, int64_t blen) {
    if (alen != blen) return 0;
    if (alen <= 0) return 1;
    uint64_t i = 0, un = (uint64_t)alen;
    svbool_t pg = svwhilelt_b8(i, un);
    while (svptest_any(svptrue_b8(), pg)) {
        svbool_t neq = svcmpne_u8(pg, svld1_u8(pg, a + i), svld1_u8(pg, b + i));
        if (svptest_any(pg, neq)) return 0;
        i += svcntb();
        pg = svwhilelt_b8(i, un);
    }
    return 1;
}
