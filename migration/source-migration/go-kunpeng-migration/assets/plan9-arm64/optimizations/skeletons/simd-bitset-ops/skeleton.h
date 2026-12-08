/* Bitset set-algebra (AND/OR), Hamming distance & fused intersection popcount template.
 * SPDX-License-Identifier: MulanPSL-2.0
 */
#ifndef KUNPENG_TEMPLATE_SIMD_BITSET_OPS_H
#define KUNPENG_TEMPLATE_SIMD_BITSET_OPS_H

#include <stdint.h>
#include "numeric_ops.h"

static inline uint64_t kp_bitset_and_popcount_auto(const uint8_t *a, const uint8_t *b, int64_t n) {
#if defined(__ARM_FEATURE_SVE)
    return kp_bitset_and_popcount_sve(a, b, n);
#elif defined(__ARM_NEON)
    return kp_bitset_and_popcount_neon(a, b, n);
#else
    return kp_bitset_and_popcount_scalar(a, b, n);
#endif
}

static inline uint64_t kp_hamming_bytes_auto(const uint8_t *a, const uint8_t *b, int64_t n) {
#if defined(__ARM_FEATURE_SVE)
    return kp_hamming_bytes_sve(a, b, n);
#elif defined(__ARM_NEON)
    return kp_hamming_bytes_neon(a, b, n);
#else
    return kp_hamming_bytes_scalar(a, b, n);
#endif
}

static inline void kp_bytes_and_auto(uint8_t *dst, const uint8_t *a, const uint8_t *b, int64_t n) {
#if defined(__ARM_FEATURE_SVE)
    kp_bytes_and_sve(dst, a, b, n);
#elif defined(__ARM_NEON)
    kp_bytes_and_neon(dst, a, b, n);
#else
    kp_bytes_and_scalar(dst, a, b, n);
#endif
}

#endif /* KUNPENG_TEMPLATE_SIMD_BITSET_OPS_H */
