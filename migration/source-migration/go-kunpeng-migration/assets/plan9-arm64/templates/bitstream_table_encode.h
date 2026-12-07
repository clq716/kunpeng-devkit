/* Batched variable-length bitstream token/symbol encoding skeleton (asm2arm_tool).
 * Groups 4 table lookups + kp_code_concat_batch4_u64 commits per outer loop step.
 * SPDX-License-Identifier: MulanPSL-2.0
 */
#ifndef KUNPENG_TEMPLATE_BITSTREAM_TABLE_ENCODE_H
#define KUNPENG_TEMPLATE_BITSTREAM_TABLE_ENCODE_H

#include <stdint.h>
#include "bitbuf_ops.h"

/* Packed code table entry layout: bits[0..47] = code, bits[48..63] = nbits (1..32). */
static inline __attribute__((always_inline)) void kp_bs_encode_step4_u64(
    uint8_t **dst, uint64_t *bitbuf, uint32_t *bitcnt,
    const uint64_t *code_tbl, const uint8_t *src4
) {
    uint64_t e0 = code_tbl[src4[0]];
    uint64_t e1 = code_tbl[src4[1]];
    uint64_t e2 = code_tbl[src4[2]];
    uint64_t e3 = code_tbl[src4[3]];
    uint64_t mask = (1ULL << 48) - 1ULL;
    kp_code_concat_batch4_u64(
        dst, bitbuf, bitcnt,
        e0 & mask, (uint32_t)(e0 >> 48),
        e1 & mask, (uint32_t)(e1 >> 48),
        e2 & mask, (uint32_t)(e2 >> 48),
        e3 & mask, (uint32_t)(e3 >> 48)
    );
}

static inline int64_t kp_bs_encode_loop_u64(
    uint8_t *dst, const uint8_t *src, int64_t n, const uint64_t *code_tbl
) {
    uint8_t *op = dst;
    uint64_t bitbuf = 0;
    uint32_t bitcnt = 0;
    int64_t i = 0;
    for (; i + 4 <= n; i += 4) {
        kp_bs_encode_step4_u64(&op, &bitbuf, &bitcnt, code_tbl, src + i);
    }
    for (; i < n; i++) {
        uint64_t e = code_tbl[src[i]];
        uint32_t nb = (uint32_t)(e >> 48);
        bitbuf |= (e & ((1ULL << 48) - 1ULL)) << (bitcnt & 63u);
        bitcnt += nb;
        while (bitcnt >= 8u) {
            *op++ = (uint8_t)bitbuf;
            bitbuf >>= 8;
            bitcnt -= 8u;
        }
    }
    while (bitcnt > 0u) {
        *op++ = (uint8_t)bitbuf;
        bitbuf >>= 8;
        bitcnt = (bitcnt > 8u) ? (bitcnt - 8u) : 0u;
    }
    return (int64_t)(op - dst);
}

#endif /* KUNPENG_TEMPLATE_BITSTREAM_TABLE_ENCODE_H */
