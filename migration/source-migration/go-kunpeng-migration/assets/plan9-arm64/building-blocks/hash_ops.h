/* Freestanding ARM64 rolling hash & CRC32C micro-kernels.
 * SPDX-License-Identifier: MulanPSL-2.0
 */
#ifndef KUNPENG_HASH_OPS_H
#define KUNPENG_HASH_OPS_H

#include <stdint.h>
#if defined(__ARM_FEATURE_CRC32)
#include <arm_acle.h>
#endif

static inline uint32_t kp_hash4_mul(uint32_t v, uint32_t prime, uint32_t shift) {
    return (v * prime) >> shift;
}

static inline uint32_t kp_hash6_mul(uint64_t v, uint64_t prime, uint32_t shift) {
    return (uint32_t)(((v << 16) * prime) >> shift);
}

#if defined(__ARM_FEATURE_CRC32)
static inline uint32_t kp_hash4_crc32c(uint32_t v, uint32_t mask) {
    return __crc32cw(0u, v) & mask;
}

static inline uint32_t kp_crc32c_update_hw(uint32_t crc, const uint8_t *p, int64_t n) {
    crc = ~crc;
    int64_t i = 0;
    for (; i + 8 <= n; i += 8) {
        uint64_t w;
        __builtin_memcpy(&w, p + i, 8);
        crc = __crc32cd(crc, w);
    }
    if (i + 4 <= n) {
        uint32_t w;
        __builtin_memcpy(&w, p + i, 4);
        crc = __crc32cw(crc, w);
        i += 4;
    }
    if (i + 2 <= n) {
        uint16_t w;
        __builtin_memcpy(&w, p + i, 2);
        crc = __crc32ch(crc, w);
        i += 2;
    }
    if (i < n) {
        crc = __crc32cb(crc, p[i]);
    }
    return ~crc;
}
#endif

#endif /* KUNPENG_HASH_OPS_H */
