/* Freestanding ARM64 byte-scan, nibble-table classification & popcount building blocks.
 * Zero over-read past buffer length (PROT_NONE guard-page safe).
 * SPDX-License-Identifier: MulanPSL-2.0
 */
#ifndef KUNPENG_SIMD_SCAN_OPS_H
#define KUNPENG_SIMD_SCAN_OPS_H

#include <stdint.h>
#if defined(__ARM_NEON)
#include <arm_neon.h>
#endif
#if defined(__ARM_FEATURE_SVE)
#include <arm_sve.h>
#endif

#if defined(__ARM_NEON)
/* Extract a 4-bit-per-lane bitmask from a 16-byte compare result (replacement for x86 PMOVMSKB).
 * Lane k is non-zero when mask[k] has MSB set; first set byte index = __builtin_ctzll(m) >> 2.
 */
static inline uint64_t kp_movemask_neon(uint8x16_t mask) {
    uint8x8_t nibbles = vshrn_n_u16(vreinterpretq_u16_u8(mask), 4);
    return vget_lane_u64(vreinterpret_u64_u8(nibbles), 0);
}

/* Dual-nibble VTBL character classification for parsers (JSON/CSV/HTTP/UTF-8). */
static inline uint8x16_t kp_classify_nibble_tbl_neon(
    uint8x16_t v, uint8x16_t lo_tbl, uint8x16_t hi_tbl
) {
    uint8x16_t lo = vandq_u8(v, vdupq_n_u8(0x0f));
    uint8x16_t hi = vshrq_n_u8(v, 4);
    return vandq_u8(vqtbl1q_u8(lo_tbl, lo), vqtbl1q_u8(hi_tbl, hi));
}

/* Bounded forward byte search using NEON + kp_movemask_neon; returns offset or -1. */
static inline int64_t kp_find_byte_neon(const uint8_t *p, int64_t n, uint8_t needle) {
    if (n <= 0) return -1;
    uint8x16_t vn = vdupq_n_u8(needle);
    int64_t i = 0;
    while (i + 16 <= n) {
        uint8x16_t v = vld1q_u8(p + i);
        uint64_t m = kp_movemask_neon(vceqq_u8(v, vn));
        if (m != 0) {
            return i + (int64_t)(__builtin_ctzll(m) >> 2);
        }
        i += 16;
    }
    for (; i < n; i++) {
        if (p[i] == needle) return i;
    }
    return -1;
}
#endif

#if defined(__ARM_FEATURE_SVE)
static inline int64_t kp_find_byte_sve(const uint8_t *p, int64_t n, uint8_t needle) {
    if (n <= 0) return -1;
    uint64_t i = 0;
    uint64_t un = (uint64_t)n;
    svuint8_t vn = svdup_n_u8(needle);
    svbool_t pg = svwhilelt_b8(i, un);
    while (svptest_any(svptrue_b8(), pg)) {
        svuint8_t v = svld1_u8(pg, p + i);
        svbool_t eq = svcmpeq_u8(pg, v, vn);
        if (svptest_any(pg, eq)) {
            svbool_t before = svbrkb_b_z(pg, eq);
            return (int64_t)(i + svcntp_b8(pg, before));
        }
        i += svcntb();
        pg = svwhilelt_b8(i, un);
    }
    return -1;
}
#endif

static inline int64_t kp_count_byte_scalar(const uint8_t *p, int64_t n, uint8_t needle) {
    if (n <= 0) return 0;
    int64_t count = 0;
    for (int64_t i = 0; i < n; i++) {
        count += (p[i] == needle);
    }
    return count;
}

#if defined(__ARM_NEON)
/* 255-round chunked 8-bit accumulation avoids widening overhead per vector. */
static inline int64_t kp_count_byte_neon(const uint8_t *p, int64_t n, uint8_t needle) {
    if (n <= 0) return 0;
    uint8x16_t vn = vdupq_n_u8(needle);
    int64_t total = 0;
    int64_t i = 0;
    while (i + 16 <= n) {
        uint8x16_t acc = vdupq_n_u8(0);
        int rounds = 0;
        while (i + 16 <= n && rounds < 255) {
            uint8x16_t eq = vceqq_u8(vld1q_u8(p + i), vn);
            acc = vsubq_u8(acc, eq);
            i += 16;
            rounds++;
        }
        total += (int64_t)vaddlvq_u8(acc);
    }
    for (; i < n; i++) {
        total += (p[i] == needle);
    }
    return total;
}
#endif

#if defined(__ARM_FEATURE_SVE)
static inline int64_t kp_count_byte_sve(const uint8_t *p, int64_t n, uint8_t needle) {
    if (n <= 0) return 0;
    uint64_t i = 0;
    uint64_t un = (uint64_t)n;
    uint64_t total = 0;
    svuint8_t vn = svdup_n_u8(needle);
    svbool_t pg = svwhilelt_b8(i, un);
    while (svptest_any(svptrue_b8(), pg)) {
        svbool_t eq = svcmpeq_u8(pg, svld1_u8(pg, p + i), vn);
        total += svcntp_b8(pg, eq);
        i += svcntb();
        pg = svwhilelt_b8(i, un);
    }
    return (int64_t)total;
}
#endif

static inline uint64_t kp_popcount_scalar(const uint8_t *p, int64_t n) {
    if (n <= 0) return 0;
    uint64_t total = 0;
    int64_t i = 0;
    for (; i + 8 <= n; i += 8) {
        uint64_t w;
        __builtin_memcpy(&w, p + i, 8);
        total += (uint64_t)__builtin_popcountll(w);
    }
    for (; i < n; i++) {
        total += (uint64_t)__builtin_popcount((unsigned int)p[i]);
    }
    return total;
}

#if defined(__ARM_NEON)
/* 64B chunked vcntq_u8 + widening pairwise reduction (guards uint8 overflow at <= 31*16B). */
static inline uint64_t kp_popcount_neon(const uint8_t *p, int64_t n) {
    if (n <= 0) return 0;
    uint64_t total = 0;
    int64_t i = 0;
    while (i + 64 <= n) {
        uint8x16_t acc8 = vdupq_n_u8(0);
        int chunks = 0;
        while (i + 64 <= n && chunks < 7) {
            uint8x16_t c0 = vcntq_u8(vld1q_u8(p + i));
            uint8x16_t c1 = vcntq_u8(vld1q_u8(p + i + 16));
            uint8x16_t c2 = vcntq_u8(vld1q_u8(p + i + 32));
            uint8x16_t c3 = vcntq_u8(vld1q_u8(p + i + 48));
            acc8 = vaddq_u8(acc8, vaddq_u8(vaddq_u8(c0, c1), vaddq_u8(c2, c3)));
            i += 64;
            chunks++;
        }
        total += (uint64_t)vaddlvq_u8(acc8);
    }
    while (i + 16 <= n) {
        total += (uint64_t)vaddlvq_u8(vcntq_u8(vld1q_u8(p + i)));
        i += 16;
    }
    for (; i < n; i++) {
        total += (uint64_t)__builtin_popcount((unsigned int)p[i]);
    }
    return total;
}
#endif

#if defined(__ARM_FEATURE_SVE)
static inline uint64_t kp_popcount_sve(const uint8_t *p, int64_t n) {
    if (n <= 0) return 0;
    uint64_t i = 0;
    uint64_t un = (uint64_t)n;
    uint64_t total = 0;
    svbool_t pg = svwhilelt_b8(i, un);
    while (svptest_any(svptrue_b8(), pg)) {
        svuint8_t cnt = svcnt_u8_z(pg, svld1_u8(pg, p + i));
        total += svaddv_u8(pg, cnt);
        i += svcntb();
        pg = svwhilelt_b8(i, un);
    }
    return total;
}
#endif

#endif /* KUNPENG_SIMD_SCAN_OPS_H */
