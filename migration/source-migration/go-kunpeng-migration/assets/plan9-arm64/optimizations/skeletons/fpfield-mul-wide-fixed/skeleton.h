/* Parameterized fixed-width prime-field wide-multiply skeleton.
 *
 * Structure: callers own the double-width limb buffer (2*nlimbs limbs) and
 * bind one thin wrapper per prime; the hot product is the shared
 * kp_fp_mul_wide_u64 primitive. With a compile-time limb count the compiler
 * fully unrolls the zero fill and the row-wise accumulate into straight-line
 * MUL/UMULH + ADDS/ADCS chains, matching the shape of hand-written
 * schoolbook/Karatsuba leaf multiply assembly (the UMULH high-half chain is
 * the key ARM64 multiply idiom).
 *
 * Rules encoded structurally:
 *   1. Do NOT vectorize the multiply carry chain: NEON/SVE have no lane-wide
 *      64x64->128 UMULH, so SIMD only adds cross-lane shuffles here.
 *   2. Do NOT bake prime constants into this skeleton: operands stay
 *      caller-owned arrays so one skeleton serves any limb count.
 *   3. Do NOT copy-paste per-width product bodies; every fixed width binds
 *      the same generic loop so fixes propagate to all callers.
 *
 * SPDX-License-Identifier: MulanPSL-2.0
 */
#ifndef KUNPENG_FPFIELD_MUL_WIDE_FIXED_H
#define KUNPENG_FPFIELD_MUL_WIDE_FIXED_H

#include <stdint.h>
#include "crypto_storage_ops.h"

/* Bind a compile-time limb count: z (2*nlimbs limbs, caller-owned and
 * disjoint from the inputs) = x * y.
 *   uint64_t z[16];
 *   KP_FPFIELD_MUL_WIDE_DECLARE(fp8_mul_wide, 8)
 *   fp8_mul_wide(z, x, y);
 */
#define KP_FPFIELD_MUL_WIDE_DECLARE(name, nlimbs)                               \
    static inline void name(uint64_t *z, const uint64_t *x, const uint64_t *y) \
    {                                                                           \
        for (int64_t i = 0; i < 2 * (int64_t)(nlimbs); i++) {                  \
            z[i] = 0;                                                           \
        }                                                                       \
        kp_fp_mul_wide_u64(z, x, y, (int64_t)(nlimbs));                        \
    }

#endif /* KUNPENG_FPFIELD_MUL_WIDE_FIXED_H */
