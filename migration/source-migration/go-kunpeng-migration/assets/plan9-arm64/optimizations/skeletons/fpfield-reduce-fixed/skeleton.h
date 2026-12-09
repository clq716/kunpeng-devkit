/* Parameterized fixed-width prime-field final reduction skeleton.
 *
 * Structure: callers own the limb storage and the modulus constant
 * array (bound to their own field element structs) and instantiate one
 * thin wrapper per limb count; the hot chain is the shared
 * kp_fp_reduce_chain_u64 primitive (subtract p, expand the borrow into
 * an all-ones mask, add p back under the mask). With a compile-time
 * constant limb count the compiler fully unrolls the chain into
 * straight-line code, matching the shape of hand-written fixed-width
 * final-reduction assembly.
 *
 * Rules encoded structurally:
 *   1. Do NOT vectorize the per-limb borrow chain: each limb depends on
 *      the previous limb borrow/carry, so SIMD only adds cross-lane
 *      moves here.
 *   2. Do NOT bake modulus constants into this skeleton: the modulus
 *      stays a caller-owned read-only array so one skeleton serves any
 *      prime, including sparse forms with equal or zero low limbs.
 *   3. Keep fixed-width wrappers as thin macro-generated bindings over
 *      the generic loop; do not copy-paste per-width chain bodies (they
 *      drift apart on fixes).
 *
 * SPDX-License-Identifier: MulanPSL-2.0
 */
#ifndef KUNPENG_FPFIELD_REDUCE_FIXED_H
#define KUNPENG_FPFIELD_REDUCE_FIXED_H

#include <stdint.h>
#include "crypto_storage_ops.h"

/* Bind a compile-time limb count and the caller-owned modulus array:
 *   static const uint64_t myp[8] = { ... };   p, little-endian limbs
 *   KP_FPFIELD_REDUCE_DECLARE(fp8_reduce, 8, myp)
 * Contract: x in [0, 2*p) on entry, x in [0, p) on return.
 */
#define KP_FPFIELD_REDUCE_DECLARE(name, nlimbs, p_array)        \
    static inline void name(uint64_t *x)                        \
    {                                                           \
        kp_fp_reduce_chain_u64(x, (p_array), (int64_t)(nlimbs)); \
    }

#endif /* KUNPENG_FPFIELD_REDUCE_FIXED_H */
