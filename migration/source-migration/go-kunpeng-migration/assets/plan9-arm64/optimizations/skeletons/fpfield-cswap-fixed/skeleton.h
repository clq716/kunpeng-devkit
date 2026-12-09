/* Parameterized constant-time conditional-swap skeleton for prime-field
 * elements.
 *
 * Structure: callers own the limb storage (fixed-capacity arrays bound to
 * their own state structs) and instantiate one thin wrapper per limb count;
 * the hot operation is the shared kp_fp_cswap_mask_u64 primitive. With a
 * compile-time constant limb count the compiler fully unrolls the loop into
 * straight-line code, matching the shape of hand-written conditional-swap
 * assembly (per-limb XOR/AND/XOR mask blocks, or paired loads with EQ/NE
 * select groups writing both arrays).
 *
 * Rules encoded structurally:
 *   1. Do NOT branch on the choice value: the swap must stay mask-based or
 *      select-based and constant-time for any selector byte.
 *   2. Do NOT copy-paste per-width loop bodies; keep fixed-width wrappers as
 *      thin macro-generated bindings over the shared primitive (they drift
 *      apart on fixes otherwise).
 *   3. Do NOT apply the swap to only one of the two arrays: the difference
 *      (x ^ y) masked by the selector must be XORed back into both x and y.
 *   4. Do NOT fold caller policy into this layer: which swaps to perform in
 *      a ladder or key-agreement state machine is decided one layer above;
 *      this skeleton only executes one unconditional-shape swap.
 *   5. Keep the hot path allocation-free: limb storage is caller-owned.
 *
 * SPDX-License-Identifier: MulanPSL-2.0
 */
#ifndef KUNPENG_FPFIELD_CSWAP_FIXED_H
#define KUNPENG_FPFIELD_CSWAP_FIXED_H

#include <stdint.h>
#include "crypto_storage_ops.h"

#define KP_FPFIELD_CSWAP_FIXED_DECLARE(name, nwords)                          \
    static inline void name(uint64_t *x, uint64_t *y, uint64_t choice)        \
    {                                                                         \
        kp_fp_cswap_mask_u64(x, y, (int64_t)(nwords), choice);                \
    }

/* Pre-instantiated common field widths:
 * w8  = 512-bit field element buffer (8 limbs),
 * w12 = 768-bit field element buffer (12 limbs).
 * Both arrays are written in place; the choice selector accepts any nonzero
 * value as "swap". */
KP_FPFIELD_CSWAP_FIXED_DECLARE(kp_fp_cswap_w8, 8)
KP_FPFIELD_CSWAP_FIXED_DECLARE(kp_fp_cswap_w12, 12)

#endif /* KUNPENG_FPFIELD_CSWAP_FIXED_H */
