/* Parameterized fixed-width big-integer wide-addition skeleton.
 *
 * Structure: callers own the limb storage (fixed-capacity arrays bound to their
 * own state structs) and instantiate one thin wrapper per limb count; the hot
 * loop is the shared kp_bigint_add_carry_u64 primitive. With a compile-time
 * constant limb count the compiler fully unrolls the loop into straight-line
 * code with one serial carry chain, matching the shape of hand-written
 * wide-add assembly (paired loads/stores interleaved into the chain).
 *
 * Semantics for double-width limb buffers (two stacked single-field arrays in
 * one buffer): adding the full buffer wraps modulo 2^(64*nwords); the carry
 * out of the top limb is discarded by the fixed-width wrappers. A caller that
 * needs the carry reads it from the variable-length kernel instead.
 *
 * Rules encoded structurally:
 *   1. Do NOT vectorize the carry chain: each limb sum depends on the previous
 *      limb carry-out, so SIMD only adds cross-lane moves here.
 *   2. Do NOT copy-paste per-width loop bodies; keep fixed-width wrappers as
 *      thin macro-generated bindings over the generic loop (they drift apart
 *      on fixes otherwise).
 *   3. Do NOT fold protocol-level exceptional-value handling into this
 *      arithmetic: degenerate inputs (for example an all-zero intermediate)
 *      are blinded by the caller with a constant-time select on secret data;
 *      the arithmetic kernel itself must stay unconditional.
 *   4. Keep the hot path allocation-free: limb storage is caller-owned.
 *
 * SPDX-License-Identifier: MulanPSL-2.0
 */
#ifndef KUNPENG_BIGINT_ADD_FIXEDWIDTH_H
#define KUNPENG_BIGINT_ADD_FIXEDWIDTH_H

#include <stdint.h>
#include "crypto_storage_ops.h"

#define KP_BIGINT_ADD_FIXEDWIDTH_DECLARE(name, nwords)                         \
    static inline void name(uint64_t *z, const uint64_t *x,                    \
                            const uint64_t *y)                                 \
    {                                                                          \
        (void)kp_bigint_add_carry_u64(z, x, y, (int64_t)(nwords), 0);          \
    }

/* Pre-instantiated common double-width limb buffers:
 * w16 = 1024-bit buffer, w24 = 1536-bit buffer.
 * The wrappers return nothing: the top carry is discarded by the fixed-width
 * binding (truncation modulo 2^(64*nwords)). */
KP_BIGINT_ADD_FIXEDWIDTH_DECLARE(kp_bigint_add_wide_w16, 16)
KP_BIGINT_ADD_FIXEDWIDTH_DECLARE(kp_bigint_add_wide_w24, 24)

#endif /* KUNPENG_BIGINT_ADD_FIXEDWIDTH_H */
