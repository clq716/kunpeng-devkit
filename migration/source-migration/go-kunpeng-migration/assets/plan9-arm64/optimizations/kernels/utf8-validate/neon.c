#include <stdint.h>
#include <arm_neon.h>

static inline uint8_t kp_utf8_validate_scalar_range(const uint8_t *p, int64_t n) {
    int64_t i = 0;
    while (i < n) {
        while (i + 8 <= n) {
            uint64_t w;
            __builtin_memcpy(&w, p + i, 8);
            if (w & 0x8080808080808080ULL) break;
            i += 8;
        }
        if (i >= n) break;
        uint8_t c = p[i];
        if (c < 0x80u) {
            i++;
            continue;
        }
        if (c < 0xC2u) {
            return 0;
        }
        if (c <= 0xDFu) {
            if (i + 2 > n) return 0;
            if ((p[i + 1] & 0xC0u) != 0x80u) return 0;
            i += 2;
        } else if (c <= 0xEFu) {
            if (i + 3 > n) return 0;
            uint8_t c1 = p[i + 1];
            uint8_t c2 = p[i + 2];
            if ((c1 & 0xC0u) != 0x80u || (c2 & 0xC0u) != 0x80u) return 0;
            if (c == 0xE0u && c1 < 0xA0u) return 0;
            if (c == 0xEDu && c1 >= 0xA0u) return 0;
            i += 3;
        } else if (c <= 0xF4u) {
            if (i + 4 > n) return 0;
            uint8_t c1 = p[i + 1];
            uint8_t c2 = p[i + 2];
            uint8_t c3 = p[i + 3];
            if ((c1 & 0xC0u) != 0x80u || (c2 & 0xC0u) != 0x80u || (c3 & 0xC0u) != 0x80u) return 0;
            if (c == 0xF0u && c1 < 0x90u) return 0;
            if (c == 0xF4u && c1 >= 0x90u) return 0;
            i += 4;
        } else {
            return 0;
        }
    }
    return 1;
}

/* RFC 3629 bitmask tables:
 *   0x01 TOO_SHORT, 0x02 TOO_LONG, 0x04 OVERLONG_3, 0x08 TOO_LARGE,
 *   0x10 SURROGATE, 0x20 OVERLONG_2, 0x40 OVERLONG_4, 0x80 TWO_CONTS
 */
static const uint8_t UTF8_BYTE1_HIGH[16] = {
    0x02, 0x02, 0x02, 0x02, 0x02, 0x02, 0x02, 0x02,
    0x80, 0x80, 0x80, 0x80,
    0x21, 0x01, 0x15, 0x49,
};
static const uint8_t UTF8_BYTE1_LOW[16] = {
    0xE7, 0xA3, 0x83, 0x83, 0x8B, 0xCB, 0xCB, 0xCB,
    0xCB, 0xCB, 0xCB, 0xCB, 0xCB, 0xDB, 0xCB, 0xCB,
};
static const uint8_t UTF8_BYTE2_HIGH[16] = {
    0x01, 0x01, 0x01, 0x01, 0x01, 0x01, 0x01, 0x01,
    0xE6, 0xAE, 0xBA, 0xBA,
    0x01, 0x01, 0x01, 0x01,
};
static const uint8_t UTF8_INCOMPLETE_THRESH[16] = {
    0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF,
    0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xEF, 0xDF, 0xBF,
};

uint8_t kp_utf8_validate_neon(const uint8_t *p, int64_t n) {
    uint8x16_t tbl_b1_hi = vld1q_u8(UTF8_BYTE1_HIGH);
    uint8x16_t tbl_b1_lo = vld1q_u8(UTF8_BYTE1_LOW);
    uint8x16_t tbl_b2_hi = vld1q_u8(UTF8_BYTE2_HIGH);
    uint8x16_t thresh = vld1q_u8(UTF8_INCOMPLETE_THRESH);
    uint8x16_t mask0f = vdupq_n_u8(0x0Fu);
    uint8x16_t lim_e0 = vdupq_n_u8(0xDFu);
    uint8x16_t lim_f0 = vdupq_n_u8(0xEFu);
    uint8x16_t bit80 = vdupq_n_u8(0x80u);
    uint8x16_t zero = vdupq_n_u8(0);

    uint8x16_t prev_input = zero;
    uint8x16_t prev_incomplete = zero;
    uint8x16_t err = zero;

    int64_t i = 0;
    while (i + 16 <= n) {
        /* 64-byte ASCII fast path when no incomplete multi-byte char pending */
        if (i + 64 <= n) {
            uint8x16_t v0 = vld1q_u8(p + i);
            uint8x16_t v1 = vld1q_u8(p + i + 16);
            uint8x16_t v2 = vld1q_u8(p + i + 32);
            uint8x16_t v3 = vld1q_u8(p + i + 48);
            uint8x16_t combined = vorrq_u8(vorrq_u8(v0, v1), vorrq_u8(v2, v3));
            if (vmaxvq_u8(combined) < 0x80u) {
                err = vorrq_u8(err, prev_incomplete);
                prev_input = v3;
                prev_incomplete = zero;
                i += 64;
                continue;
            }
        }
        uint8x16_t cur = vld1q_u8(p + i);
        if (vmaxvq_u8(cur) < 0x80u) {
            err = vorrq_u8(err, prev_incomplete);
            prev_input = cur;
            prev_incomplete = zero;
            i += 16;
            continue;
        }
        uint8x16_t prev1 = vextq_u8(prev_input, cur, 15);
        uint8x16_t byte1_hi = vqtbl1q_u8(tbl_b1_hi, vshrq_n_u8(prev1, 4));
        uint8x16_t byte1_lo = vqtbl1q_u8(tbl_b1_lo, vandq_u8(prev1, mask0f));
        uint8x16_t byte2_hi = vqtbl1q_u8(tbl_b2_hi, vshrq_n_u8(cur, 4));
        uint8x16_t sc = vandq_u8(vandq_u8(byte1_hi, byte1_lo), byte2_hi);

        uint8x16_t prev2 = vextq_u8(prev_input, cur, 14);
        uint8x16_t prev3 = vextq_u8(prev_input, cur, 13);
        uint8x16_t is_3rd = vqsubq_u8(prev2, lim_e0);
        uint8x16_t is_4th = vqsubq_u8(prev3, lim_f0);
        uint8x16_t must23 = vcgtq_u8(vorrq_u8(is_3rd, is_4th), zero);
        uint8x16_t must23_80 = vandq_u8(must23, bit80);
        uint8x16_t e = veorq_u8(must23_80, sc);

        err = vorrq_u8(err, e);
        prev_input = cur;
        prev_incomplete = vqsubq_u8(cur, thresh);
        i += 16;
    }

    if (vmaxvq_u8(err) != 0) {
        return 0;
    }

    int64_t tail_start = i;
    if (vmaxvq_u8(prev_incomplete) != 0) {
        int64_t back = 1;
        while (back <= 3 && back <= i && (p[i - back] & 0xC0u) == 0x80u) {
            back++;
        }
        tail_start = i - back;
        if (tail_start < 0) tail_start = 0;
    }
    return kp_utf8_validate_scalar_range(p + tail_start, n - tail_start);
}
