/* Parameterized fixed-width Montgomery wide reduction (REDC) skeleton.
 *
 * Structure: callers own the limb storage, the modulus constant array and the
 * reduction constant, bind one thin wrapper per prime, and instantiate per
 * field-element struct; the hot chain is the shared kp_fp_mont_reduce_u64
 * primitive (column-wise comba REDC over a three-word carry). With a
 * compile-time limb count and constant modulus/inversion arrays the compiler
 * fully unrolls the columns into straight-line MUL/UMULH + ADDS/ADCS/ADC
 * chains, matching the shape of hand-written fixed-width rdc assembly; fixed
 * tiers may further cache the per-row multipliers in a caller-owned scratch
 * of nlimbs words, which the generic loop cannot do without allocation.
 *
 * Rules encoded structurally:
 *   1. Do NOT vectorize the carry chain: NEON/SVE have no lane-wide 64x64
 *      128 UMULH and the column carry is serial, so SIMD only adds cross-lane
 *      moves here.
 *   2. Do NOT bake prime constants into this skeleton: the modulus and the
 *      reduction constant stay caller-owned read-only arrays/values so one
 *      skeleton serves any odd prime, including sparse forms with zero or
 *      equal low limbs.
 *   3. Do NOT copy-paste per-width reduction bodies; every fixed width binds
 *      the same generic loop so fixes propagate to all callers.
 *   4. Keep the semi-reduced contract: the wrapper returns 0 <= z < 2*p; the
 *      canonical [0, p) form is the separate final-reduction operator.
 *
 * SPDX-License-Identifier: MulanPSL-2.0
 */
#ifndef KUNPENG_FPFIELD_MONT_REDUCE_FIXED_H
#define KUNPENG_FPFIELD_MONT_REDUCE_FIXED_H

#include <stdint.h>
#include "crypto_storage_ops.h"

/* Bind a compile-time limb count, the caller-owned modulus array and the
 * reduction constant p0inv = -p[0]^-1 mod 2^64 (low word of p[0]*p0inv is
 * all ones):
 *   static const uint64_t myp[8] = { ... };
 *   KP_FPFIELD_MONT_REDUCE_DECLARE(fp8_rdc, 8, myp, myp0inv)
 * Contract: x < p * 2^(64*nlimbs) as 2*nlimbs read-only limbs; z in
 * [0, 2*p), disjoint from x. z[0..nlimbs) = x * R^-1 mod p.
 */
#define KP_FPFIELD_MONT_REDUCE_DECLARE(name, nlimbs, p_array, p0inv_const)      \
    static inline void name(uint64_t *z, const uint64_t *x)                    \
    {                                                                          \
        kp_fp_mont_reduce_u64((z), (x), (p_array), (int64_t)(nlimbs),          \
                              (p0inv_const));                                   \
    }

#endif /* KUNPENG_FPFIELD_MONT_REDUCE_FIXED_H */
