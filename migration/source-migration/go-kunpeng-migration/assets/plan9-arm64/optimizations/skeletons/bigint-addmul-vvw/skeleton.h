/* Parameterized fixed-width big-integer multiply-accumulate skeleton.
 *
 * Structure: callers own the limb storage (a fixed-capacity digit array bound to
 * their own state struct) and instantiate one thin wrapper per limb count; the hot
 * loop is the shared kp_bigint_addmul_carry_u64 primitive. With a compile-time
 * constant limb count the compiler fully unrolls the loop into straight-line code
 * with one serial carry chain, matching the shape of hand-written fixed-width
 * multiply-accumulate assembly.
 *
 * Rules encoded structurally:
 *   1. Do NOT vectorize the per-limb carry chain: each limb store depends on the
 *      previous limb carry-out, so SIMD only adds cross-lane moves here.
 *   2. Do NOT fold the z += x*y low-half add and the carry absorb into a second
 *      pass; both carries must fold into the product high half within the same
 *      iteration or the result diverges from the two-carry scalar contract.
 *   3. Keep fixed-width wrappers as thin macro-generated bindings over the generic
 *      loop; do not copy-paste per-width loop bodies (they drift apart on fixes).
 *
 * SPDX-License-Identifier: MulanPSL-2.0
 */
#ifndef KUNPENG_BIGINT_ADDMUL_VVW_H
#define KUNPENG_BIGINT_ADDMUL_VVW_H

#include <stdint.h>
#include "crypto_storage_ops.h"

#define KP_BIGINT_ADDMUL_VVW_DECLARE(name, nwords)                             \
    static inline uint64_t name(uint64_t *z, const uint64_t *x, uint64_t y)    \
    {                                                                          \
        return kp_bigint_addmul_carry_u64(z, x, (int64_t)(nwords), y);         \
    }

/* Pre-instantiated common modulus widths in 64-bit limbs:
 * w16 = 1024-bit, w24 = 1536-bit, w32 = 2048-bit. */
KP_BIGINT_ADDMUL_VVW_DECLARE(kp_bigint_addmul_vvw_w16, 16)
KP_BIGINT_ADDMUL_VVW_DECLARE(kp_bigint_addmul_vvw_w24, 24)
KP_BIGINT_ADDMUL_VVW_DECLARE(kp_bigint_addmul_vvw_w32, 32)

#endif /* KUNPENG_BIGINT_ADDMUL_VVW_H */
