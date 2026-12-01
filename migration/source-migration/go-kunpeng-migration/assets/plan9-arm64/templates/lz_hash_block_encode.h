/* Parameterized LZ rolling-hash block encoder skeleton (c2plan9).
 *
 * Enforces 32-bit+ table element width via _Static_assert to structurally prevent
 * uint16_t position truncation regressions on >64KB inputs, keeps fast literal copy
 * inline via NEON, and isolates slow literal/copy emitters cleanly so c2plan9 --batch
 * deduplicates shared static helpers across hash/offset variants.
 *
 * SPDX-License-Identifier: MulanPSL-2.0
 */
#ifndef KUNPENG_TEMPLATE_LZ_HASH_BLOCK_ENCODE_H
#define KUNPENG_TEMPLATE_LZ_HASH_BLOCK_ENCODE_H

#include <stdint.h>
#include "hash_ops.h"
#include "match_ops.h"

#ifndef KP_TABLE_ELEM_T
#define KP_TABLE_ELEM_T uint32_t
#endif

_Static_assert(sizeof(KP_TABLE_ELEM_T) >= 4, "Hash position table must be >= 32-bit to prevent >64KB truncation");

static inline uint32_t kp_lz_read32(const uint8_t *p) {
    uint32_t v;
    __builtin_memcpy(&v, p, 4);
    return v;
}

static inline uint64_t kp_lz_read64(const uint8_t *p) {
    uint64_t v;
    __builtin_memcpy(&v, p, 8);
    return v;
}

/* Forward match length extension bounded by src_limit; scalar 8B+ctzll stays GPR-fast for LZ77. */
static inline int64_t kp_lz_extend_match(const uint8_t *a, const uint8_t *b, const uint8_t *b_limit) {
    int64_t n = (int64_t)(b_limit - b);
    if (n <= 0) return 0;
    return kp_match_len_scalar(a, b, n);
}

/* Fast literal block store: caller verifies sufficient dst capacity (overrun <= 16B slack optional). */
static inline void kp_lz_copy_literals_fast(uint8_t *dst, const uint8_t *src, int64_t length) {
    kp_copy_nonoverlap_neon(dst, src, length);
}

/* Shared helper for varint / length encoding (deduplicated across --batch variants by c2plan9). */
static uint8_t * __attribute__((noinline)) kp_lz_emit_uvarint(uint8_t *dst, uint64_t v) {
    while (v >= 0x80u) {
        *dst++ = (uint8_t)(v | 0x80u);
        v >>= 7;
    }
    *dst++ = (uint8_t)v;
    return dst;
}

#endif /* KUNPENG_TEMPLATE_LZ_HASH_BLOCK_ENCODE_H */
