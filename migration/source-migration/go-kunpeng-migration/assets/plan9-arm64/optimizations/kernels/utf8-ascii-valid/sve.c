#include <arm_sve.h>
#include <stdint.h>
uint8_t utf8_ascii_valid_sve(const uint8_t *p, int64_t n) {
    if (n <= 0) return 1;
    uint64_t i = 0, un = (uint64_t)n;
    svuint8_t acc = svdup_u8(0);
    svbool_t pg = svwhilelt_b8(i, un);
    while (svptest_any(svptrue_b8(), pg)) {
        acc = svorr_u8_m(pg, acc, svld1_u8(pg, p + i));
        i += svcntb();
        pg = svwhilelt_b8(i, un);
    }
    return svmaxv_u8(svptrue_b8(), acc) < 0x80 ? 1 : 0;
}
