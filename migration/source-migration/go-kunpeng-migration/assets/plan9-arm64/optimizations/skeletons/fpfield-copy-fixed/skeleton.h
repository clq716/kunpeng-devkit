/* Parameterized fixed-width prime-field element copy skeleton.
 *
 * Structure: callers own the limb storage (fixed-capacity buffers bound to
 * their own field element structs) and instantiate one thin wrapper per limb
 * count; the hot operation is the shared kp_fp_copy_limb_u64 primitive. With
 * a compile-time constant limb count the compiler lowers the loop into
 * paired LDP/STP or NEON multi-register load/store sequences, matching the
 * shape of hand-written fixed-width element copy assembly.
 *
 * Rules encoded structurally:
 *   1. Do NOT add a self-copy or empty early-out: the copy must stay a
 *      full-width, constant-time straight-line sequence for any element.
 *   2. Do NOT interpret or transform limb values: the copy is bit-exact and
 *      independent of the numeric representation (Montgomery or canonical).
 *   3. Keep fixed-width wrappers as thin macro-generated bindings over the
 *      shared primitive; do not copy-paste per-width loop bodies (they drift
 *      apart on fixes, and a missing return between capability tiers has
 *      historically made the fallback tier fall through into the next tier).
 *
 * SPDX-License-Identifier: MulanPSL-2.0
 */
#ifndef KUNPENG_FPFIELD_COPY_FIXED_H
#define KUNPENG_FPFIELD_COPY_FIXED_H

#include <stdint.h>
#include "crypto_storage_ops.h"

/* Bind a compile-time limb count:
 *   KP_FPFIELD_COPY_FIXED_DECLARE(fp4_copy, 4)
 */
#define KP_FPFIELD_COPY_FIXED_DECLARE(name, nlimbs)                             \
    static inline void name(uint64_t *dst, const uint64_t *src)                \
    {                                                                           \
        kp_fp_copy_limb_u64(dst, src, (int64_t)(nlimbs));                      \
    }

/* Pre-instantiated common field widths:
 * w4  = 256-bit field element buffer (4 limbs),
 * w8  = 512-bit field element buffer (8 limbs).
 * The copy is bit-exact over all limbs; dst may alias src exactly. */
KP_FPFIELD_COPY_FIXED_DECLARE(kp_fp_copy_w4, 4)
KP_FPFIELD_COPY_FIXED_DECLARE(kp_fp_copy_w8, 8)

#endif /* KUNPENG_FPFIELD_COPY_FIXED_H */
