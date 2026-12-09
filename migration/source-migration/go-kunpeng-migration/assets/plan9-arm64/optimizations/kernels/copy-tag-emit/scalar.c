#include <stdint.h>
#include "codec_ops.h"

/*
 * Copy-tag token emitter for byte-aligned line formats: one tag byte plus a
 * fixed-width little-endian offset field, repeated until the requested
 * (offset, length) back-reference is fully covered.
 *
 * Token shapes (tag byte low 2 bits = type):
 *   type 1: 2 bytes total, tag = (offset>>8)<<5 | (length-4)<<2 | 1,
 *           valid for length 4..11 and offset < 2048.
 *   type 2: 3 bytes total, tag = (length-1)<<2 | 2, offset as LE16.
 *   type 3: 5 bytes total, tag = (length-1)<<2 | 3, offset as LE32
 *           (extended profile, offset >= 65536 only).
 *
 * Canonical chunking policy (vanilla profile):
 *   while length >= 68: one type-2 token of length 64;
 *   if length > 64:     one type-2 token of length 60, which keeps the tail
 *                       in the 5..7 range eligible for the 2-byte type-1 form
 *                       (64+4 / 64-4 asymmetric thresholds are intentional);
 *   tail: type 1 when length < 12 && offset < 2048, else type 2.
 *   offset >= 65536 switches to the extended profile: type-3 tokens chunked
 *   by 64, tail token of the remaining 1..64.
 *
 * Preconditions: 4 <= length, 1 <= offset <= 0xffffffff. Emission is bounded
 * by dst_len: tokens are written only while they fully fit in the remaining
 * capacity, and emission stops at the first token that would overflow, so no
 * write ever crosses dst + dst_len (guard-page safe). Returns the total
 * number of bytes written, or 0 (writing nothing) when the input is outside
 * the contract or the very first token does not fit.
 */
int64_t EmitCopyTagScalar(uint8_t *dst, int64_t dst_len, int64_t offset, int64_t length) {
    uint8_t *p = dst;
    if (length < 4 || offset < 1) {
        return 0;
    }
    /* remaining writable capacity; every token write is bounded by it */
    int64_t cap = dst_len;
    if (offset > 0xffff) {
        if (offset > 0xffffffff) {
            return 0;
        }
        while (length > 64) {
            if (cap < 5) {
                return (int64_t)(p - dst);
            }
            *p++ = (uint8_t)((63u << 2) | 3u);
            kp_put_le32_scalar(p, (uint32_t)offset);
            p += 4;
            cap -= 5;
            length -= 64;
        }
        if (cap < 5) {
            return (int64_t)(p - dst);
        }
        *p++ = (uint8_t)(((uint32_t)(length - 1) << 2) | 3u);
        kp_put_le32_scalar(p, (uint32_t)offset);
        p += 4;
        return (int64_t)(p - dst);
    }
    while (length >= 68) {
        if (cap < 3) {
            return (int64_t)(p - dst);
        }
        *p++ = (uint8_t)((63u << 2) | 2u);
        kp_put_le16_scalar(p, (uint16_t)offset);
        p += 2;
        cap -= 3;
        length -= 64;
    }
    if (length > 64) {
        if (cap < 3) {
            return (int64_t)(p - dst);
        }
        *p++ = (uint8_t)((59u << 2) | 2u);
        kp_put_le16_scalar(p, (uint16_t)offset);
        p += 2;
        cap -= 3;
        length -= 60;
    }
    if (length >= 12 || offset >= 2048) {
        if (cap < 3) {
            return (int64_t)(p - dst);
        }
        *p++ = (uint8_t)(((uint32_t)(length - 1) << 2) | 2u);
        kp_put_le16_scalar(p, (uint16_t)offset);
        p += 2;
    } else {
        if (cap < 2) {
            return (int64_t)(p - dst);
        }
        *p++ = (uint8_t)(((uint32_t)(offset >> 8) << 5) | ((uint32_t)(length - 4) << 2) | 1u);
        *p++ = (uint8_t)(offset & 0xffu);
    }
    return (int64_t)(p - dst);
}
