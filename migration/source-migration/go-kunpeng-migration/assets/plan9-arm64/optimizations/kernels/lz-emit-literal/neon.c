#include <stdint.h>
#include <arm_neon.h>
#include "codec_ops.h"

/* Byte pointers may be unaligned. Each pair covers exactly 32 bytes. */
static inline void copy32_neon(uint8_t *d, const uint8_t *s) {
    const uint8x16_t lo = vld1q_u8(s);
    const uint8x16_t hi = vld1q_u8(s + 16);
    vst1q_u8(d, lo);
    vst1q_u8(d + 16, hi);
}

/* Positive length, disjoint slices. Head and tail stores may overlap each
 * other, but always write the same source bytes to the common positions. */
static inline void copy_forward_neon(uint8_t *d, const uint8_t *s, int64_t n) {
    if (n > 32) {
        int64_t i = 0;
        while (n - i > 64) {
            copy32_neon(d + i, s + i);
            copy32_neon(d + i + 32, s + i + 32);
            i += 64;
        }
        /* At most 64 bytes remain. The last block is inside the original
         * span even if it overlaps a preceding 64-byte iteration. */
        if (n - i > 32) {
            copy32_neon(d + i, s + i);
        }
        copy32_neon(d + (n - 32), s + (n - 32));
    } else if (n >= 16) {
        vst1q_u8(d, vld1q_u8(s));
        vst1q_u8(d + (n - 16), vld1q_u8(s + (n - 16)));
    } else if (n >= 8) {
        vst1_u8(d, vld1_u8(s));
        vst1_u8(d + (n - 8), vld1_u8(s + (n - 8)));
    } else if (n >= 4) {
        /* Fixed-size builtins permit byte alignment without a uint32_t cast. */
        __builtin_memcpy(d, s, 4);
        __builtin_memcpy(d + (n - 4), s + (n - 4), 4);
    } else {
        d[0] = s[0];
        d[n >> 1] = s[n >> 1];
        d[n - 1] = s[n - 1];
    }
}

/* Same bounded header and disjoint-slice contract as the scalar tier. */
int64_t kp_lz_emit_literal_neon(uint8_t *dst, int64_t dst_len, const uint8_t *lit, int64_t lit_len) {
    const int64_t hdr = kp_lz_literal_header(dst, dst_len, lit_len);
    if (hdr == 0) {
        return 0;
    }
    copy_forward_neon(dst + hdr, lit, lit_len);
    return hdr + lit_len;
}
