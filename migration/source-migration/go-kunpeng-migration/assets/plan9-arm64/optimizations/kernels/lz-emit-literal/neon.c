#include <stdint.h>
#include <arm_neon.h>
#include "codec_ops.h"

/* Copy n bytes forward with two overlapping 16-byte head/tail chunks plus a
 * 16-byte-stride middle loop. Reads and writes stay inside [0, n): the tail
 * chunk starts at n-16 >= 0, so no over-read even when the last byte sits on
 * a guard page. */
static inline void copy_forward_neon(uint8_t *d, const uint8_t *s, int64_t n) {
    if (n >= 16) {
        int64_t t = n - 16;
        vst1q_u8(d, vld1q_u8(s));
        vst1q_u8(d + t, vld1q_u8(s + t));
        int64_t i = 16;
        for (; i + 16 <= t; i += 16) {
            vst1q_u8(d + i, vld1q_u8(s + i));
        }
        for (; i < t; i++) {
            d[i] = s[i];
        }
    } else {
        for (int64_t i = 0; i < n; i++) {
            d[i] = s[i];
        }
    }
}

/* Emit one line-format literal block into dst; NEON tier.
 * Header computation is identical to the scalar tier; only the body copy is
 * vectorized (16-byte unaligned loads/stores, head+tail overlap), mirroring
 * the short/long copy split of the source assembly.
 * lit_len <= 0 returns 0 and writes nothing. Returns header + lit_len. */
int64_t kp_lz_emit_literal_neon(uint8_t *dst, int64_t dst_len, const uint8_t *lit, int64_t lit_len) {
    if (lit_len <= 0) {
        return 0;
    }
    {
        uint32_t m = (uint32_t)(lit_len - 1);
        int64_t hdr_bytes = (m <= 60) ? 1 : (m <= 255) ? 2 : (m <= 65535) ? 3 : 4;
        if (hdr_bytes + 1 > dst_len || lit_len > dst_len - hdr_bytes - 1) {
            return 0; /* insufficient capacity: write nothing (guard-page safe) */
        }
    }
    uint32_t n = (uint32_t)(lit_len - 1);
    int64_t hdr;
    if (n < 60u) {
        dst[0] = (uint8_t)(n << 2);
        hdr = 1;
    } else if (n < 256u) {
        dst[0] = 0xF0u;
        dst[1] = (uint8_t)n;
        hdr = 2;
    } else if (n < 65536u) {
        dst[0] = 0xF4u;
        kp_put_le16_scalar(dst + 1, (uint16_t)n);
        hdr = 3;
    } else if (n < 0x1000000u) {
        dst[0] = 0xF8u;
        kp_put_le24_scalar(dst + 1, n);
        hdr = 4;
    } else {
        dst[0] = 0xFCu;
        kp_put_le32_scalar(dst + 1, n);
        hdr = 5;
    }
    copy_forward_neon(dst + hdr, lit, lit_len);
    return hdr + lit_len;
}

