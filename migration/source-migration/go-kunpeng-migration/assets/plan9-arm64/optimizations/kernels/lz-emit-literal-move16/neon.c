#include <stdint.h>
#include <arm_neon.h>
#include "codec_ops.h"

/* n in [1, 64]. Read both ends before storing, so the two spans may
 * overlap in any direction, including being identical. Head and tail accesses
 * pair by exact width and never touch bytes outside the two n-byte spans.
 * Fixed-size builtins permit byte alignment without a wider pointer cast. */
static inline __attribute__((always_inline)) void move16_copy_small(uint8_t *d, const uint8_t *s, int64_t n) {
    if (n >= 33) {
        /* [0, 32) and [n - 32, n) tile or overlap inside the span. */
        const uint8x16_t a = vld1q_u8(s);
        const uint8x16_t b = vld1q_u8(s + 16);
        const uint8x16_t c = vld1q_u8(s + (n - 32));
        const uint8x16_t e = vld1q_u8(s + (n - 16));
        vst1q_u8(d, a);
        vst1q_u8(d + 16, b);
        vst1q_u8(d + (n - 32), c);
        vst1q_u8(d + (n - 16), e);
    } else if (n >= 17) {
        const uint8x16_t a = vld1q_u8(s);
        const uint8x16_t b = vld1q_u8(s + (n - 16));
        vst1q_u8(d, a);
        vst1q_u8(d + (n - 16), b);
    } else if (n >= 9) {
        const uint8x8_t a = vld1_u8(s);
        const uint8x8_t b = vld1_u8(s + (n - 8));
        vst1_u8(d, a);
        vst1_u8(d + (n - 8), b);
    } else if (n >= 5) {
        uint32_t a, b;
        __builtin_memcpy(&a, s, 4);
        __builtin_memcpy(&b, s + (n - 4), 4);
        __builtin_memcpy(d, &a, 4);
        __builtin_memcpy(d + (n - 4), &b, 4);
    } else if (n >= 3) {
        uint16_t a, b;
        __builtin_memcpy(&a, s, 2);
        __builtin_memcpy(&b, s + (n - 2), 2);
        __builtin_memcpy(d, &a, 2);
        __builtin_memcpy(d + (n - 2), &b, 2);
    } else if (n == 2) {
        uint16_t a;
        __builtin_memcpy(&a, s, 2);
        __builtin_memcpy(d, &a, 2);
    } else {
        const uint8_t a = s[0];
        d[0] = a;
    }
}

/* The two spans inside a 65..128-byte move may overlap. */
static inline __attribute__((always_inline)) void move16_copy_mid(uint8_t *d, const uint8_t *s, int64_t n) {
    const uint8x16_t a = vld1q_u8(s);
    const uint8x16_t b = vld1q_u8(s + 16);
    const uint8x16_t c = vld1q_u8(s + 32);
    const uint8x16_t e = vld1q_u8(s + 48);
    const uint8x16_t f = vld1q_u8(s + (n - 64));
    const uint8x16_t g = vld1q_u8(s + (n - 48));
    const uint8x16_t h = vld1q_u8(s + (n - 32));
    const uint8x16_t j = vld1q_u8(s + (n - 16));
    vst1q_u8(d, a);
    vst1q_u8(d + 16, b);
    vst1q_u8(d + 32, c);
    vst1q_u8(d + 48, e);
    vst1q_u8(d + (n - 64), f);
    vst1q_u8(d + (n - 48), g);
    vst1q_u8(d + (n - 32), h);
    vst1q_u8(d + (n - 16), j);
}

/* The caller guarantees n plus the actual header size writable bytes.
 * An assembly caller may leave dst_len unset. The source may overlap the
 * header, so read it only after emitting all bytes of the length. */
int64_t kp_lz_emit_literal_move16(uint8_t *dst, int64_t dst_len, const uint8_t *src, int64_t n) {
    (void)dst_len;
    if ((uint64_t)n - 1 >= 65536) return 0;
    /* At most three header bytes are required in this length domain. */
    const int64_t hdr = kp_lz_literal_header(dst, n + 3, n);
    uint8_t *const out = dst + hdr;
    if (n <= 64) {
        move16_copy_small(out, src, n);
    } else if (n <= 128) {
        move16_copy_mid(out, src, n);
    } else if ((uintptr_t)out - (uintptr_t)src < (uintptr_t)n) {
        /* Modular uintptr_t difference, no pointer subtraction: out runs
         * ahead inside the src span. Copy back to front, tail at the front. */
        int64_t i = n;
        while (i >= 64) {
            i -= 64;
            move16_copy_small(out + i, src + i, 64);
        }
        if (i != 0) {
            move16_copy_small(out, src, i);
        }
    } else {
        /* Disjoint spans or out below src. Copy front to back, tail at the
         * end. Full chunks never read past src + n. */
        int64_t i = 0;
        if (n >= 1024 && (uintptr_t)src - (uintptr_t)out >= 64) {
            /* A full first store may be repeated. Only do it when it cannot
             * overwrite any unread source before the first aligned block. */
            i = 64 - ((uintptr_t)out & 63);
            move16_copy_small(out, src, 64);
        }
        while (n - i >= 64) {
            move16_copy_small(out + i, src + i, 64);
            i += 64;
        }
        if (i != n) {
            move16_copy_small(out + i, src + i, n - i);
        }
    }
    return hdr + n;
}
