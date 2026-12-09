/* Parameterized fixed-width constant-time conditional overwrite skeleton.
 *
 * Structure: callers own the limb storage (their own field element structs)
 * and instantiate one thin wrapper per limb count; the hot select is the
 * shared kp_fp_cmov_u64 primitive, which normalizes the selector through a
 * nonzero mask so every nonzero choice fully overwrites z with x. With a
 * compile-time constant limb count the compiler unrolls the loop into a
 * straight-line masked select, matching the shape of hand-written
 * fixed-width conditional-move assembly.
 *
 * Rules encoded structurally:
 *   1. Do NOT branch on the selector: the choice is secret material, so the
 *      select must stay a branch-free AND/OR/XOR mask with no
 *      data-dependent memory access.
 *   2. Do NOT build the mask by negating the raw selector: only a normalized
 *      all-ones/all-zeros mask is correct for any nonzero selector value
 *      (kp_fp_nonzero_mask_u64 inside kp_fp_cmov_u64).
 *   3. Do NOT redefine macros already exported by sibling skeletons: this
 *      header uses a distinct macro name so it can coexist with the
 *      modular-add skeleton bindings in one translation unit.
 *
 * SPDX-License-Identifier: MulanPSL-2.0
 */
#ifndef KUNPENG_FPFIELD_CMOV_FIXED_H
#define KUNPENG_FPFIELD_CMOV_FIXED_H

#include <stdint.h>
#include "crypto_storage_ops.h"

/* Bind a compile-time limb count: z = choice ? x : z, constant time.
 *   KP_FPFIELD_CMOV_FIXED_DECLARE(fp8_cmov, 8)
 */
#define KP_FPFIELD_CMOV_FIXED_DECLARE(name, nlimbs)                             \
    static inline void name(uint64_t *z, const uint64_t *x, uint64_t choice)    \
    {                                                                           \
        kp_fp_cmov_u64(z, x, (int64_t)(nlimbs), choice);                       \
    }

#endif /* KUNPENG_FPFIELD_CMOV_FIXED_H */
