/* 4-way vertical NEON ARX cipher/hash block template (ChaCha20 RFC 8439, zero cross-lane shuffle).
 * SPDX-License-Identifier: MulanPSL-2.0
 */
#ifndef KUNPENG_TEMPLATE_CRYPTO_ARX_4WAY_H
#define KUNPENG_TEMPLATE_CRYPTO_ARX_4WAY_H

#include <stdint.h>
#include "crypto_storage_ops.h"

static inline void kp_arx_chacha20_4way(
    uint8_t out[256], const uint32_t key[8], const uint32_t nonce[3], uint32_t counter
) {
#if defined(__ARM_NEON)
    kp_chacha20_blocks4_neon(out, key, nonce, counter);
#else
    (void)out; (void)key; (void)nonce; (void)counter;
#endif
}

#endif /* KUNPENG_TEMPLATE_CRYPTO_ARX_4WAY_H */
