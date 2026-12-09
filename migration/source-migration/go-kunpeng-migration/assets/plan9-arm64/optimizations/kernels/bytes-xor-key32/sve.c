#include <stdint.h>
#include <arm_sve.h>

void kp_mask_bytes32_sve(uint8_t *dst, int64_t dlen, const uint8_t *src, int64_t slen, uint32_t mask) {
    int64_t n = dlen < slen ? dlen : slen;
    svuint8_t vk = svreinterpret_u8_u32(svdup_u32(mask));
    int64_t i = 0;
    svbool_t pg = svwhilelt_b8_s64(i, n);
    while (svptest_any(svptrue_b8(), pg)) {
        svst1_u8(pg, dst + i, sveor_u8_x(pg, svld1_u8(pg, src + i), vk));
        i += (int64_t)svcntb();
        pg = svwhilelt_b8_s64(i, n);
    }
}
