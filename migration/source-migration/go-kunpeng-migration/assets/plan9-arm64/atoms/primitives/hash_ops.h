/* Freestanding ARM64 rolling hash & CRC32C micro-kernels.
 * SPDX-License-Identifier: MulanPSL-2.0
 */
#ifndef KUNPENG_HASH_OPS_H
#define KUNPENG_HASH_OPS_H

#include <stdint.h>
#if defined(__ARM_FEATURE_CRC32)
#include <arm_acle.h>
#endif
#if defined(__ARM_FEATURE_CRC32) && defined(__ARM_FEATURE_CRYPTO)
#include <arm_neon.h>
#endif

static inline uint32_t kp_hash4_mul(uint32_t v, uint32_t prime, uint32_t shift) {
    return (v * prime) >> shift;
}

static inline uint32_t kp_hash6_mul(uint64_t v, uint64_t prime, uint32_t shift) {
    return (uint32_t)(((v << 16) * prime) >> shift);
}

/* 32-bit rotates: the shared ARX micro-op of MD5/SHA-family and ChaCha-style
 * rounds. r is taken modulo 32; r == 0 returns v unchanged (no UB shift).
 * On ARM64 constant r folds to a single ROR with inverted immediate. */
static inline uint32_t kp_rotl32_scalar(uint32_t v, uint32_t r) {
    r &= 31u;
    return (v << r) | (v >> ((32u - r) & 31u));
}

static inline uint32_t kp_rotr32_scalar(uint32_t v, uint32_t r) {
    r &= 31u;
    return (v >> r) | (v << ((32u - r) & 31u));
}

static inline uint64_t kp_rotl64_scalar(uint64_t v, uint32_t r) {
    r &= 63u;
    return (v << r) | (v >> ((64u - r) & 63u));
}

static inline uint64_t kp_rotr64_scalar(uint64_t v, uint32_t r) {
    r &= 63u;
    return (v >> r) | (v << ((64u - r) & 63u));
}

#if defined(__ARM_FEATURE_CRC32)
static inline uint32_t kp_hash4_crc32c(uint32_t v, uint32_t mask) {
    return __crc32cw(0u, v) & mask;
}

static inline uint32_t kp_crc32_ieee_update_hw(uint32_t crc, const uint8_t *p, int64_t n) {
    crc = ~crc;
    int64_t i = 0;
    for (; i + 8 <= n; i += 8) {
        uint64_t w;
        __builtin_memcpy(&w, p + i, 8);
        crc = __crc32d(crc, w);
    }
    if (i + 4 <= n) {
        uint32_t w;
        __builtin_memcpy(&w, p + i, 4);
        crc = __crc32w(crc, w);
        i += 4;
    }
    if (i + 2 <= n) {
        uint16_t w;
        __builtin_memcpy(&w, p + i, 2);
        crc = __crc32h(crc, w);
        i += 2;
    }
    if (i < n) {
        crc = __crc32b(crc, p[i]);
    }
    return ~crc;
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

#if defined(__ARM_FEATURE_CRYPTO)
/* 3-way interleaved CRC32C + PMULL folding (breaks serial 2-cycle __crc32cd chain).
 * Exact GF(2) reflected Castagnoli (0x82f63b78) shift constants:
 *   K_1024 = 0x170076fa (x^(8*1024)), K_2048 = 0xa51b6135 (x^(8*2048)).
 */
static inline uint32_t kp_crc32c_3way_hw(uint32_t crc, const uint8_t *p, int64_t n) {
    if (n < 3072) {
        return kp_crc32c_update_hw(crc, p, n);
    }
    const uint64_t K_1024 = 0x170076faULL;
    const uint64_t K_2048 = 0xa51b6135ULL;
    uint32_t c0 = ~crc;
    int64_t i = 0;
    while (i + 3072 <= n) {
        uint32_t c1 = 0u;
        uint32_t c2 = 0u;
        const uint8_t *p0 = p + i;
        const uint8_t *p1 = p + i + 1024;
        const uint8_t *p2 = p + i + 2048;
        for (int64_t j = 0; j < 1024; j += 8) {
            uint64_t w0, w1, w2;
            __builtin_memcpy(&w0, p0 + j, 8);
            __builtin_memcpy(&w1, p1 + j, 8);
            __builtin_memcpy(&w2, p2 + j, 8);
            c0 = __crc32cd(c0, w0);
            c1 = __crc32cd(c1, w1);
            c2 = __crc32cd(c2, w2);
        }
        uint64_t f0 = (uint64_t)vmull_p64((poly64_t)c0, (poly64_t)K_2048);
        uint64_t f1 = (uint64_t)vmull_p64((poly64_t)c1, (poly64_t)K_1024);
        c0 = __crc32cd(0u, f0 ^ f1) ^ c2;
        i += 3072;
    }
    return kp_crc32c_update_hw(~c0, p + i, n - i);
}
#endif
#endif

#endif /* KUNPENG_HASH_OPS_H */
