#include <stdint.h>
#include <arm_sve.h>

static inline int is_ascii_ws(uint8_t c) {
    return c == 0x20u || c == 0x09u || c == 0x0Au || c == 0x0Du;
}

int64_t kp_skip_whitespace_sve(const uint8_t *p, int64_t n) {
    if (n <= 0 || !is_ascii_ws(p[0])) return 0;
    int64_t i = 0;
    int64_t vl = (int64_t)svcntb();
    while (i < n) {
        svbool_t pg = svwhilelt_b8_s64(i, n);
        svuint8_t v = svld1_u8(pg, p + i);
        svbool_t ws = svorr_b_z(
            pg,
            svorr_b_z(pg, svcmpeq_n_u8(pg, v, 0x20u), svcmpeq_n_u8(pg, v, 0x09u)),
            svorr_b_z(pg, svcmpeq_n_u8(pg, v, 0x0Au), svcmpeq_n_u8(pg, v, 0x0Du))
        );
        svbool_t non_ws = svbic_b_z(pg, pg, ws);
        if (svptest_any(pg, non_ws)) {
            svbool_t before = svbrkb_b_z(pg, non_ws);
            return i + (int64_t)svcntp_b8(pg, before);
        }
        i += vl;
    }
    return n;
}
