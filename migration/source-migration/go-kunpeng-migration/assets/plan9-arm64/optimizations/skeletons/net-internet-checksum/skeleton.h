/* RFC 1071 16-bit Internet ones-complement checksum template (scalar / NEON / SVE).
 * Chunked 64-bit folding prevents 32-bit overflow; odd trailing byte treated as low byte.
 * SPDX-License-Identifier: MulanPSL-2.0
 */
#ifndef KUNPENG_TEMPLATE_NET_INTERNET_CHECKSUM_H
#define KUNPENG_TEMPLATE_NET_INTERNET_CHECKSUM_H

#include <stdint.h>
#include "crypto_storage_ops.h"

static inline uint16_t kp_internet_sum_auto(const uint8_t *p, int64_t n) {
#if defined(__ARM_FEATURE_SVE)
    return kp_internet_sum_sve(p, n);
#elif defined(__ARM_NEON)
    return kp_internet_sum_neon(p, n);
#else
    return kp_internet_sum_scalar(p, n);
#endif
}

#endif /* KUNPENG_TEMPLATE_NET_INTERNET_CHECKSUM_H */
