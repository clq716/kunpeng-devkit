#include <stdint.h>
#include <arm_neon.h>

static inline int is_ascii_ws(uint8_t c) {
    return c == 0x20u || c == 0x09u || c == 0x0Au || c == 0x0Du;
}

int64_t kp_skip_whitespace_neon(const uint8_t *p, int64_t n) {
    if (n <= 0 || !is_ascii_ws(p[0])) return 0;
    uint8x16_t v_sp = vdupq_n_u8(0x20u);
    uint8x16_t v_ht = vdupq_n_u8(0x09u);
    uint8x16_t v_lf = vdupq_n_u8(0x0Au);
    uint8x16_t v_cr = vdupq_n_u8(0x0Du);
    int64_t i = 0;
    for (; i + 16 <= n; i += 16) {
        uint8x16_t v = vld1q_u8(p + i);
        uint8x16_t m = vorrq_u8(
            vorrq_u8(vceqq_u8(v, v_sp), vceqq_u8(v, v_ht)),
            vorrq_u8(vceqq_u8(v, v_lf), vceqq_u8(v, v_cr))
        );
        uint8x16_t non_ws = vmvnq_u8(m);
        uint8x8_t narrowed = vshrn_n_u16(vreinterpretq_u16_u8(non_ws), 4);
        uint64_t bits = vget_lane_u64(vreinterpret_u64_u8(narrowed), 0);
        if (bits != 0) {
            return i + (int64_t)(__builtin_ctzll(bits) >> 2);
        }
    }
    while (i < n && is_ascii_ws(p[i])) {
        i++;
    }
    return i;
}
