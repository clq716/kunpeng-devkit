/* Quantized u8/i8 dot-product template with automatic UDOT/SDOT vs ARMv8.0 NEON dispatch.
 * Inner chunks capped at <= 16384B prevent 32-bit accumulator overflow before 64-bit folding.
 * SPDX-License-Identifier: MulanPSL-2.0
 */
#ifndef KUNPENG_TEMPLATE_SIMD_INT_DOTPROD_H
#define KUNPENG_TEMPLATE_SIMD_INT_DOTPROD_H

#include <stdint.h>
#include "numeric_ops.h"

static inline uint64_t kp_dot_u8_auto(const uint8_t *a, const uint8_t *b, int64_t n) {
#if defined(__ARM_FEATURE_DOTPROD)
    return kp_dot_u8_dotprod(a, b, n);
#elif defined(__ARM_NEON)
    return kp_dot_u8_neon(a, b, n);
#else
    return kp_dot_u8_scalar(a, b, n);
#endif
}

static inline int64_t kp_dot_i8_auto(const int8_t *a, const int8_t *b, int64_t n) {
#if defined(__ARM_FEATURE_DOTPROD)
    return kp_dot_i8_dotprod(a, b, n);
#elif defined(__ARM_NEON)
    return kp_dot_i8_neon(a, b, n);
#else
    return kp_dot_i8_scalar(a, b, n);
#endif
}

#endif /* KUNPENG_TEMPLATE_SIMD_INT_DOTPROD_H */
