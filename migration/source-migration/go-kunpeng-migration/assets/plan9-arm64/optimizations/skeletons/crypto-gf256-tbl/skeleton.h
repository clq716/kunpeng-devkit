/* Constant-time GF(2^8) split-nibble dual-TBL erasure-coding multiply-XOR template.
 * Guard-page safe on both 16B lookup tables and arbitrary data slice lengths.
 * SPDX-License-Identifier: MulanPSL-2.0
 */
#ifndef KUNPENG_TEMPLATE_CRYPTO_GF256_TBL_H
#define KUNPENG_TEMPLATE_CRYPTO_GF256_TBL_H

#include <stdint.h>
#include "crypto_storage_ops.h"

static inline void kp_gf256_mul_xor_auto(
    uint8_t *dst, const uint8_t *src, int64_t n,
    const uint8_t tbl_lo[16], const uint8_t tbl_hi[16]
) {
#if defined(__ARM_FEATURE_SVE)
    kp_gf256_mul_xor_sve(dst, src, n, tbl_lo, tbl_hi);
#elif defined(__ARM_NEON)
    kp_gf256_mul_xor_neon(dst, src, n, tbl_lo, tbl_hi);
#else
    kp_gf256_mul_xor_scalar(dst, src, n, tbl_lo, tbl_hi);
#endif
}

#endif /* KUNPENG_TEMPLATE_CRYPTO_GF256_TBL_H */
