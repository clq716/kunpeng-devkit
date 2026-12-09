/* Parameterized fixed-width prime-field modular subtraction skeleton.
 *
 * Structure: callers own the limb storage and the doubled-modulus constant
 * array (bound to their own field element structs) and instantiate one thin
 * wrapper per limb count; the hot chain is the shared kp_fp_modsub_2p_u64
 * primitive. With a compile-time constant limb count the compiler fully
 * unrolls the chain into straight-line code, matching the shape of
 * hand-written fixed-width field subtraction assembly.
 *
 * Rules encoded structurally:
 *   1. Do NOT vectorize the per-limb borrow chain: each limb depends on the
 *      previous limb borrow, so SIMD only adds cross-lane moves here.
 *   2. Do NOT bake modulus constants into this skeleton: the doubled modulus
 *      stays a caller-owned read-only array so one skeleton serves any prime.
 *   3. Keep fixed-width wrappers as thin macro-generated bindings over the
 *      generic loop; do not copy-paste per-width chain bodies (they drift
 *      apart on fixes).
 *
 * SPDX-License-Identifier: MulanPSL-2.0
 */
#ifndef KUNPENG_FPFIELD_MODSUB_FIXED_H
#define KUNPENG_FPFIELD_MODSUB_FIXED_H

#include <stdint.h>
#include "crypto_storage_ops.h"

/* Bind a compile-time limb count and the caller-owned doubled-modulus array:
 *   static const uint64_t my2p[8] = { ... };   2*p, little-endian limbs
 *   KP_FPFIELD_MODSUB_DECLARE(fp8_modsub, 8, my2p)
 */
#define KP_FPFIELD_MODSUB_DECLARE(name, nlimbs, p2_array)                       \
    static inline void name(uint64_t *z, const uint64_t *x, const uint64_t *y) \
    {                                                                           \
        kp_fp_modsub_2p_u64(z, x, y, (p2_array), (int64_t)(nlimbs));           \
    }

#endif /* KUNPENG_FPFIELD_MODSUB_FIXED_H */
