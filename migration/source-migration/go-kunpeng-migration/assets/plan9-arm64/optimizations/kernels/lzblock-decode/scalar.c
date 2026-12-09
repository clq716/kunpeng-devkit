/*
 * LZ/s2 block-format decoder kernel, portable scalar tier.
 *
 * Decodes one LZ block-format buffer: a tag-dispatch loop over src that
 * writes literals and executes back-reference copies into dst, and returns
 * the number of dst bytes written, or -1 when the input is malformed.
 * Signature: func s2Decode(dst, src []byte) int
 *
 * Wire format (low 2 bits of each tag byte):
 *   tag 00 literal:
 *     x = tag >> 2
 *     x <  60 : body length = x + 1, no extra bytes (1-byte op)
 *     x == 60 : 1 extra byte,  length = byte   + 1
 *     x == 61 : 2 extra bytes, length = LE16   + 1
 *     x == 62 : 3 extra bytes, length = LE24   + 1
 *     x == 63 : 4 extra bytes, length = LE32   + 1
 *     body is a plain forward copy of `length` bytes.
 *   tag 01 copy1: 2 bytes total
 *     length = 4 + ((tag >> 2) & 7)          (3-bit length field)
 *     offset = ((tag >> 5) << 8) | src[1]    (11-bit packed offset)
 *   tag 10 copy2: 3 bytes total
 *     length = 1 + (tag >> 2)
 *     offset = LE16 of src[1..2]
 *   tag 11 copy4: 5 bytes total
 *     length = 1 + (tag >> 2)
 *     offset = LE32 of src[1..4]
 *
 * Copy execution: offset is a back-reference into dst. offset == 0 is
 * corrupt (the s2 repeat extension is outside this kernel contract), so is
 * offset > d, or length past dst capacity. When offset < length the source
 * pattern overlaps the write region and the copy must stay byte-at-a-time
 * forward so each output byte feeds the next ones; otherwise it is a plain
 * forward copy (memcpy semantics) without the byte-repeat dependency.
 *
 * Bounds: every src read is bracketed by src_len, every dst write is
 * bracketed by dst_len; the function never reads past src + src_len and
 * never writes past dst + dst_len (guard-page safe). On the first structural
 * violation it stops and returns -1; dst may already hold the bytes decoded
 * so far, and callers must discard dst when the return value is negative.
 *
 * Freestanding C11: <stdint.h> only, no libc. The NEON tier in neon.c
 * accelerates the literal and non-overlap copy paths with 16-byte blocks and
 * must stay behaviorally identical to this file.
 */
#include <stdint.h>

/* plain forward copy, memcpy semantics without libc; source and destination
 * do not overlap and n is already bracketed by both buffers */
static inline void kp_s2_copy_forward(uint8_t *d, const uint8_t *s, int64_t n) {
    for (int64_t i = 0; i < n; i++) {
        d[i] = s[i];
    }
}

/* overlapping forward copy, byte-at-a-time by contract: with offset < length
 * each written byte extends the pattern, so any wider store would read or
 * write past the bounded region */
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

int64_t kp_lzblock_decode_block_scalar(uint8_t *dst, int64_t dst_len,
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
