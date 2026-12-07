/* Parameterized single-stream table-driven bitstream decode skeleton (asm2arm_tool).
 * Avoids inner-loop refill branches via outer batch bound (off >= 8) and packs
 * 4 or 8 decoded bytes into GPRs before store to eliminate STRB bottlenecks.
 *
 * Host instantiates KP_1X_ENTRY / KP_1X_NSYMS / KP_1X_OUT_SHIFT / KP_1X_DECODE_SYM
 * or uses the inline step helpers kp_1x_decode_step_u16() + kp_1x_refill_unchecked().
 * SPDX-License-Identifier: MulanPSL-2.0
 */
#ifndef KUNPENG_TEMPLATE_BITSTREAM_1X_DECODE_H
#define KUNPENG_TEMPLATE_BITSTREAM_1X_DECODE_H

#include <stdint.h>
#include <stddef.h>
#include "bitbuf_ops.h"

/* Single-symbol table decode step: table entry packs (sym << 8) | nb.
 * On ARM64, LSL shifts by (reg & 63) in hardware, so bits <<= nb avoids redundant `& 63`.
 */
static inline __attribute__((always_inline)) uint8_t kp_1x_decode_u16(
    const uint16_t *tbl, uint32_t shift_bits, uint64_t *bits, uint32_t *cons
) {
    uint64_t idx = (*bits) >> shift_bits;
    uint32_t entry = (uint32_t)tbl[idx];
    uint32_t nb = entry & 63u;
    *bits <<= nb;
    *cons += nb;
    return (uint8_t)(entry >> 8);
}

/* Batch-decode 4 symbols from a pre-shifted MSB container with one 32-bit packed store. */
static inline __attribute__((always_inline)) void kp_1x_batch4_u16(
    const uint16_t *tbl, uint32_t shift_bits,
    const uint8_t *base, uint64_t *off, uint64_t *bits, uint32_t *cons, uint8_t *dst
) {
    uint8_t s0 = kp_1x_decode_u16(tbl, shift_bits, bits, cons);
    uint8_t s1 = kp_1x_decode_u16(tbl, shift_bits, bits, cons);
    uint8_t s2 = kp_1x_decode_u16(tbl, shift_bits, bits, cons);
    uint8_t s3 = kp_1x_decode_u16(tbl, shift_bits, bits, cons);
    kp_bitbuf_pack4_u8(dst, s0, s1, s2, s3);
    kp_bitbuf_refill_tail64_unchecked(base, off, bits, cons);
    *bits <<= (*cons & 7u);
}

/* Batch-decode 8 symbols (4-bit/narrow tables) with one 64-bit packed store. */
static inline __attribute__((always_inline)) void kp_1x_batch8_u16(
    const uint16_t *tbl, uint32_t shift_bits,
    const uint8_t *base, uint64_t *off, uint64_t *bits, uint32_t *cons, uint8_t *dst
) {
    uint8_t s0 = kp_1x_decode_u16(tbl, shift_bits, bits, cons);
    uint8_t s1 = kp_1x_decode_u16(tbl, shift_bits, bits, cons);
    uint8_t s2 = kp_1x_decode_u16(tbl, shift_bits, bits, cons);
    uint8_t s3 = kp_1x_decode_u16(tbl, shift_bits, bits, cons);
    kp_bitbuf_refill_tail64_unchecked(base, off, bits, cons);
    *bits <<= (*cons & 7u);
    uint8_t s4 = kp_1x_decode_u16(tbl, shift_bits, bits, cons);
    uint8_t s5 = kp_1x_decode_u16(tbl, shift_bits, bits, cons);
    uint8_t s6 = kp_1x_decode_u16(tbl, shift_bits, bits, cons);
    uint8_t s7 = kp_1x_decode_u16(tbl, shift_bits, bits, cons);
    kp_bitbuf_pack8_u8(dst, s0, s1, s2, s3, s4, s5, s6, s7);
    kp_bitbuf_refill_tail64_unchecked(base, off, bits, cons);
    *bits <<= (*cons & 7u);
}

#ifdef KP_1X_DEFINE_LOOP
/* Optional macro-instantiated two-level steady-state 1X outer/inner decode loop.
 * Callers define KP_1X_FUNC, KP_1X_NSYMS (4 or 8), KP_1X_OUT_BYTES (4 or 8),
 * and use kp_1x_ctx_t or adapt the same two-level bound on remaining out & off >> 3.
 */
static inline int64_t kp_1x_run_loop_u16(
    const uint16_t *tbl, uint32_t shift_bits,
    const uint8_t *base, uint64_t *off, uint64_t *bits, uint32_t *cons,
    uint8_t *out, int64_t out_cap
) {
    uint8_t *op = out;
    for (;;) {
        int64_t rem = out_cap - (int64_t)(op - out);
        if (rem < KP_1X_NSYMS) break;
        uint64_t iters = (uint64_t)rem / KP_1X_NSYMS;
        uint64_t max_in = *off >> 3;
        if (max_in < iters) iters = max_in;
        if (iters == 0) break;
        uint8_t *end = op + iters * KP_1X_NSYMS;
        do {
#if KP_1X_NSYMS == 8
            kp_1x_batch8_u16(tbl, shift_bits, base, off, bits, cons, op);
#else
            kp_1x_batch4_u16(tbl, shift_bits, base, off, bits, cons, op);
#endif
            op += KP_1X_NSYMS;
        } while (op < end);
    }
    return (int64_t)(op - out);
}
#endif

#endif /* KUNPENG_TEMPLATE_BITSTREAM_1X_DECODE_H */
