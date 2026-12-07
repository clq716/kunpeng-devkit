/* Parameterized 4-stream independent-register bitstream decode skeleton (asm2arm_tool).
 * Keeps all 4 stream cursors/containers/consumed counters in independent local
 * variables mapped to ARM64 GPRs (27 GPRs available) and interleaves decode +
 * tail-unchecked refill across streams to hide L1/table load latency.
 *
 * SPDX-License-Identifier: MulanPSL-2.0
 */
#ifndef KUNPENG_TEMPLATE_BITSTREAM_4X_DECODE_H
#define KUNPENG_TEMPLATE_BITSTREAM_4X_DECODE_H

#include <stdint.h>
#include "bitbuf_ops.h"

/* Interleaved 4-stream round step: caller keeps (o0..o3, v0..v3, c0..c3) in scalar
 * locals (NEVER pack them into arrays indexed in a loop, which defeats GPR allocation).
 */
#define KP_4X_STEP_DECODE(tbl, shift_bits, v, cons, outp, off_byte) \
    do {                                                            \
        uint64_t _idx = (v) >> (shift_bits);                        \
        uint32_t _ent = (uint32_t)(tbl)[_idx];                      \
        uint32_t _nb  = _ent & 63u;                                 \
        (v) <<= _nb;                                                \
        (cons) += _nb;                                              \
        (outp)[(off_byte)] = (uint8_t)(_ent >> 8);                  \
    } while (0)

#define KP_4X_REFILL_UNCHECKED(base, off, v, cons)                  \
    do {                                                            \
        kp_bitbuf_refill_tail64_unchecked((base), &(off), &(v), &(cons)); \
        (v) <<= ((cons) & 7u);                                      \
    } while (0)

/* Compute safe batch iteration count across 4 backward tail-relative streams + 4 outputs. */
static inline uint64_t kp_4x_safe_iters(
    uint64_t off0, uint64_t off1, uint64_t off2, uint64_t off3,
    int64_t out_rem_min, uint64_t syms_per_iter
) {
    if (out_rem_min <= 0 || syms_per_iter == 0) return 0;
    uint64_t m = off0;
    if (off1 < m) m = off1;
    if (off2 < m) m = off2;
    if (off3 < m) m = off3;
    uint64_t by_in = m >> 3;
    uint64_t by_out = (uint64_t)out_rem_min / syms_per_iter;
    return (by_in < by_out) ? by_in : by_out;
}

#endif /* KUNPENG_TEMPLATE_BITSTREAM_4X_DECODE_H */
