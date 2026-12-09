#include <arm_sve.h>
#include <stdint.h>
void bytes_xor_sve(uint8_t *dst, int64_t dlen, const uint8_t *a, int64_t alen, const uint8_t *b, int64_t blen) {
    int64_t n = dlen < alen ? dlen : alen;
    if (blen < n) n = blen;
    if (n <= 0) return;
    uint64_t i = 0, un = (uint64_t)n;
    svbool_t pg = svwhilelt_b8(i, un);
    while (svptest_any(svptrue_b8(), pg)) {
        svuint8_t r = sveor_u8_x(pg, svld1_u8(pg, a + i), svld1_u8(pg, b + i));
        svst1_u8(pg, dst + i, r);
        i += svcntb();
        pg = svwhilelt_b8(i, un);
    }
}
