/*
 * LZ/s2 block-format decoder kernel, NEON tier (arm64 only).
 *
 * Same wire format, bounds rules and return contract as the scalar tier in
 * scalar.c (read that file for the full tag table): tag-dispatch loop over
 * src, writes literals and back-reference copies into dst, returns the
 * number of dst bytes written, or -1 on malformed input.
 * Signature: func s2Decode(dst, src []byte) int
 *
 * What this tier accelerates with 16-byte NEON blocks (vld1q_u8 / vst1q_u8):
 *   - literal body copy (doLit): chunked while at least 16 bytes remain in
 *     BOTH bounds, byte tail for the rest. Unlike the upstream asm fast path
 *     this never overruns the 16-byte block past the end of the region: the
 *     chunk loop runs only while i + 16 <= n, so guard pages are safe.
 *   - non-overlapping back-reference copy (offset >= length): same 16-byte
 *     chunking inside dst.
 *   - the tag/length arithmetic itself is scalar; the format is a serial
 *     data-dependent token stream, so no NEON form exists for the dispatcher.
 *
 * What stays byte-at-a-time: the overlapping forward copy (offset < length).
 * Each written byte extends the copy pattern, so a vst1q store of a stale
 * register pair would replicate the pre-copy contents instead of the growing
 * pattern and would also read/write past the bounded region. The overlap
 * loop is identical to the scalar tier.
 *
 * Behavior must be identical to scalar.c: same decoded bytes, same return
 * values, same -1 stop points and same partial dst contents on failure.
 * Freestanding C11: <stdint.h> plus <arm_neon.h> only.
 */
#include <stdint.h>
#include <arm_neon.h>

/* 16-byte block copy used by the literal and non-overlap paths; the chunk
 * loop is bounded by i + 16 <= n so it never crosses either buffer end */
static inline void kp_s2_copy_forward(uint8_t *d, const uint8_t *s, int64_t n) {
    int64_t i = 0;
    for (; i + 16 <= n; i += 16) {
        vst1q_u8(d + i, vld1q_u8(s + i));
    }
    for (; i < n; i++) {
        d[i] = s[i];
    }
}

/* overlapping forward copy stays byte-wise; see file comment */
static inline void kp_s2_copy_overlap(uint8_t *d, const uint8_t *s, int64_t n) {
    for (int64_t i = 0; i < n; i++) {
        d[i] = s[i];
    }
}

/* execute one back-reference: returns 0 on success, -1 on corruption */
static inline int kp_s2_do_copy(uint8_t *dst, int64_t dst_len, int64_t d,
                                int64_t offset, int64_t length) {
    if (offset <= 0 || offset > d) {
        return -1;
    }
    if (length > dst_len - d) {
        return -1;
    }
    if (offset >= length) {
        kp_s2_copy_forward(dst + d, dst + d - offset, length);
    } else {
        kp_s2_copy_overlap(dst + d, dst + d - offset, length);
    }
    return 0;
}

int64_t kp_lzblock_decode_block_neon(uint8_t *dst, int64_t dst_len,
                                    const uint8_t *src, int64_t src_len) {
    int64_t d = 0;
    int64_t s = 0;

    while (s < src_len) {
        uint32_t tag = src[s];
        uint32_t sel = tag & 3u;

        if (sel == 0u) {
            /* literal: x = tag >> 2, plus 0..4 escape bytes */
            uint32_t x = tag >> 2;
            int64_t extra;
            if (x < 60u) {
                extra = 0;
            } else {
                extra = (int64_t)x - 59; /* 1..4 length bytes follow */
                if (s + 1 + extra > src_len) {
                    return -1;
                }
                switch (extra) {
                case 1:
                    x = src[s + 1];
                    break;
                case 2:
                    x = (uint32_t)src[s + 1] | ((uint32_t)src[s + 2] << 8);
                    break;
                case 3:
                    x = (uint32_t)src[s + 1] | ((uint32_t)src[s + 2] << 8) |
                        ((uint32_t)src[s + 3] << 16);
                    break;
                default:
                    x = (uint32_t)src[s + 1] | ((uint32_t)src[s + 2] << 8) |
                        ((uint32_t)src[s + 3] << 16) | ((uint32_t)src[s + 4] << 24);
                    break;
                }
                s += extra;
            }
            s += 1; /* now s is the literal body offset */

            int64_t length = (int64_t)x + 1;
            if (length > dst_len - d || length > src_len - s) {
                return -1;
            }
            kp_s2_copy_forward(dst + d, src + s, length);
            d += length;
            s += length;
        } else if (sel == 1u) {
            /* copy1: 2-byte op, 3-bit length field, 11-bit packed offset */
            if (s + 2 > src_len) {
                return -1;
            }
            int64_t length = 4 + (int64_t)((tag >> 2) & 7u);
            int64_t offset = (int64_t)(((uint32_t)tag >> 5) << 8) | (int64_t)src[s + 1];
            s += 2;
            if (kp_s2_do_copy(dst, dst_len, d, offset, length) != 0) {
                return -1;
            }
            d += length;
        } else if (sel == 2u) {
            /* copy2: 3-byte op, length from tag, 16-bit offset */
            if (s + 3 > src_len) {
                return -1;
            }
            int64_t length = 1 + (int64_t)(tag >> 2);
            int64_t offset = (int64_t)((uint32_t)src[s + 1] | ((uint32_t)src[s + 2] << 8));
            s += 3;
            if (kp_s2_do_copy(dst, dst_len, d, offset, length) != 0) {
                return -1;
            }
            d += length;
        } else {
            /* copy4: 5-byte op, length from tag, 32-bit offset */
            if (s + 5 > src_len) {
                return -1;
            }
            int64_t length = 1 + (int64_t)(tag >> 2);
            int64_t offset = (int64_t)((uint32_t)src[s + 1] |
                                       ((uint32_t)src[s + 2] << 8) |
                                       ((uint32_t)src[s + 3] << 16) |
                                       ((uint32_t)src[s + 4] << 24));
            s += 5;
            if (kp_s2_do_copy(dst, dst_len, d, offset, length) != 0) {
                return -1;
            }
            d += length;
        }
    }
    return d;
}
