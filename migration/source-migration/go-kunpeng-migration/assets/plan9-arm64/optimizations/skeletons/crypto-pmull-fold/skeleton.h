/* 128-bit PMULL polynomial multiplication and 4-block aggregated GHASH folding template.
 * Reduces once per 4 blocks modulo x^128 + x^7 + x^2 + x + 1 using NIST SP 800-38D bit order.
 * SPDX-License-Identifier: MulanPSL-2.0
 */
#ifndef KUNPENG_TEMPLATE_CRYPTO_PMULL_FOLD_H
#define KUNPENG_TEMPLATE_CRYPTO_PMULL_FOLD_H

#include <stdint.h>
#include "crypto_storage_ops.h"

static inline void kp_ghash_pmull_auto(
    uint8_t state[16], const uint8_t h_key[16], const uint8_t *blocks, int64_t nblocks
) {
#if defined(__ARM_NEON) && defined(__ARM_FEATURE_CRYPTO)
    kp_ghash_update_4x_pmull(state, h_key, blocks, nblocks);
#else
    (void)state; (void)h_key; (void)blocks; (void)nblocks;
#endif
}

#endif /* KUNPENG_TEMPLATE_CRYPTO_PMULL_FOLD_H */
