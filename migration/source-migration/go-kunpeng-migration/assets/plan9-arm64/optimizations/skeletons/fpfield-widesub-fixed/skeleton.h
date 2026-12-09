/* Parameterized fixed-width wide-domain prime-field subtraction skeleton.
 *
 * Structure: callers own the double-width limb storage and the n-limb prime
 * constant array (bound to their own field element structs) and instantiate
 * one thin wrapper per limb count; the hot chain is the shared
 * kp_fp_widesub_p_u64 primitive. With a compile-time constant limb count the
 * compiler fully unrolls the borrow chain and the masked prime add-back into
 * straight-line code, matching the shape of hand-written fixed-width wide
 * subtraction assembly (SUBQ/SBBQ or SUBS/SBCS chains, the borrow
 * materialized into an all-ones mask, the prime AND-masked and added back
 * into the upper half of the 2n-limb result).
 *
 * Rules encoded structurally:
 *   1. Do NOT vectorize the per-limb borrow/carry chain: each limb depends on
 *      the previous limb borrow/carry, so SIMD only adds cross-lane moves.
 *   2. Do NOT bake prime constants into this skeleton: the prime stays a
 *      caller-owned read-only array so one skeleton serves any modulus.
 *   3. Keep fixed-width wrappers as thin macro-generated bindings over the
 *      generic loop; do not copy-paste per-width chain bodies (they drift
 *      apart on fixes).
 *
 * SPDX-License-Identifier: MulanPSL-2.0
 */
#ifndef KUNPENG_FPFIELD_WIDESUB_FIXED_H
#define KUNPENG_FPFIELD_WIDESUB_FIXED_H

#include <stdint.h>
#include "crypto_storage_ops.h"

/* Bind a compile-time narrow limb count and the caller-owned prime array:
 * the wide operands z/x/y hold 2*nlimbs limbs, p holds nlimbs limbs:
 *   static const uint64_t myP[8] = { ... };   p, little-endian limbs
 *   KP_FPFIELD_WIDESUB_DECLARE(fp8_widesub, 8, myP)
 */
#define KP_FPFIELD_WIDESUB_DECLARE(name, nlimbs, p_array)                       \
    static inline void name(uint64_t *z, const uint64_t *x, const uint64_t *y) \
    {                                                                           \
        kp_fp_widesub_p_u64(z, x, y, (p_array), (int64_t)(nlimbs));            \
    }

#endif /* KUNPENG_FPFIELD_WIDESUB_FIXED_H */
