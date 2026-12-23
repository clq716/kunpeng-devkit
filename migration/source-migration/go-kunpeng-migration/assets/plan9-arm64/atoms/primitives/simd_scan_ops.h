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
/* Extract a 4-bit-per-lane nibble bitmask from a 16-byte compare result.
 * Requires 0x00/0xff bytes. SHRN packs the high nibble of even lanes and low nibble of odd lanes.
 * Normalize raw data or classification bits before packing. Only call first_idx/next with m != 0.
 * Lane i occupies nibble i. For one bit per arbitrary byte use kp_movemask_u8x16_neon.
 */
static inline uint64_t kp_movemask_neon(uint8x16_t mask) {
    uint8x8_t nibbles = vshrn_n_u16(vreinterpretq_u16_u8(mask), 4);
    return vget_lane_u64(vreinterpret_u64_u8(nibbles), 0);
}

static inline uint64_t kp_nibble_mask_neon(uint8x16_t mask) {
    return kp_movemask_neon(mask);
}

static inline int kp_movemask_first_idx(uint64_t m) {
    return (int)(__builtin_ctzll(m) >> 2);
}

static inline uint64_t kp_movemask_next(uint64_t m) {
    int shift = __builtin_ctzll(m) & ~3;
    return m & ~(0xFULL << shift);
}

/* PMOVMSKB for arbitrary bytes.
 * bit i = bit 7 of byte i; bytes 0..7 -> bits 0..7, bytes 8..15 -> bits 8..15;
 * bits 16..31 stay zero.
 */
static inline uint32_t kp_movemask_u8x16_neon(uint8x16_t bytes) {
    uint8x16_t signs = vshrq_n_u8(bytes, 7);
    uint64x2_t m = vreinterpretq_u64_u8(signs);
    /* Each USRA adds the lane back right-shifted by 7/14/28; added positions stay
     * disjoint from accumulated ones, compacting the 8 byte signs into the lane
     * low byte (byte i -> bit i) with no constant tables. */
    m = vsraq_n_u64(m, m, 7);
    m = vsraq_n_u64(m, m, 14);
    m = vsraq_n_u64(m, m, 28);
    /* Lane low bytes hold bytes 0..7 and bytes 8..15 masks; concatenate in order. */
    uint32_t lo = (uint32_t)vgetq_lane_u64(m, 0) & 0xFFu;
    uint32_t hi = (uint32_t)vgetq_lane_u64(m, 1) & 0xFFu;
    return lo | (hi << 8);
}

/* Combine equality and extraction only if no other consumer needs the comparison. */
static inline uint32_t kp_eqmask_u8x16_neon(uint8x16_t lhs, uint8x16_t rhs) {
    return kp_movemask_u8x16_neon(vceqq_u8(lhs, rhs));
}

static inline uint32_t kp_eqmask_u8x32_neon(uint8x16x2_t lhs, uint8x16x2_t rhs) {
    /* Each compare byte is 00 or FF. Pack pairs, nibbles and bytes in lane order. */
    uint8x16_t lo = vceqq_u8(lhs.val[0], rhs.val[0]);
    uint8x16_t hi = vceqq_u8(lhs.val[1], rhs.val[1]);
    uint8x16_t two = vsriq_n_u8(vuzp2q_u8(lo, hi), vuzp1q_u8(lo, hi), 1);
    uint8x16_t four = vsriq_n_u8(vuzp2q_u8(two, two), vuzp1q_u8(two, two), 2);
    uint8x16_t eight = vsriq_n_u8(vuzp2q_u8(four, four), vuzp1q_u8(four, four), 4);
    return vgetq_lane_u32(vreinterpretq_u32_u8(eight), 0);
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
/* Each lane counts at most one match per round. Widen before adding
 * independent accumulators, even when all 255 contributions match. */
static inline int64_t kp_count_byte_neon(const uint8_t *p, int64_t n, uint8_t needle) {
    if (n <= 0) return 0;
    const uint8x16_t vn = vdupq_n_u8(needle);
    int64_t total = 0;
    /* Leave one count per lane for the last one to three vectors. */
    while (n >= 3 * 64) {
        int64_t rounds = n / 64;
        if (rounds > 254) rounds = 254;
        uint8x16_t a = vdupq_n_u8(0), b = a, c = a, d = a;
        n -= rounds * 64;
        do {
            a = vsubq_u8(a, vceqq_u8(vld1q_u8(p), vn));
            b = vsubq_u8(b, vceqq_u8(vld1q_u8(p + 16), vn));
            c = vsubq_u8(c, vceqq_u8(vld1q_u8(p + 32), vn));
            d = vsubq_u8(d, vceqq_u8(vld1q_u8(p + 48), vn));
            p += 64;
        } while (--rounds);
        if (n < 64) {
            if (n >= 16) a = vsubq_u8(a, vceqq_u8(vld1q_u8(p), vn));
            if (n >= 32) b = vsubq_u8(b, vceqq_u8(vld1q_u8(p + 16), vn));
            if (n >= 48) c = vsubq_u8(c, vceqq_u8(vld1q_u8(p + 32), vn));
            p += n & 48;
            n &= 15;
        }
        uint16x8_t ab = vpadalq_u8(vpaddlq_u8(a), b);
        uint16x8_t cd = vpadalq_u8(vpaddlq_u8(c), d);
        total += vaddlvq_u16(vaddq_u16(ab, cd));
    }
    /* Less than three full groups. Accumulate at most eleven per lane. */
    if (n >= 16) {
        uint8x16_t acc = vdupq_n_u8(0);
        for (int group = 0; group < 2 && n >= 64; group++) {
            uint8x16_t a = vceqq_u8(vld1q_u8(p), vn);
            uint8x16_t b = vceqq_u8(vld1q_u8(p + 16), vn);
            uint8x16_t c = vceqq_u8(vld1q_u8(p + 32), vn);
            uint8x16_t d = vceqq_u8(vld1q_u8(p + 48), vn);
            acc = vsubq_u8(acc, vaddq_u8(vaddq_u8(a, b), vaddq_u8(c, d)));
            p += 64;
            n -= 64;
        }
        if (n >= 16) acc = vsubq_u8(acc, vceqq_u8(vld1q_u8(p), vn));
        if (n >= 32) acc = vsubq_u8(acc, vceqq_u8(vld1q_u8(p + 16), vn));
        if (n >= 48) acc = vsubq_u8(acc, vceqq_u8(vld1q_u8(p + 32), vn));
        total += vaddlvq_u8(acc);
        p += n & 48;
        n &= 15;
    }
    if (n >= 8) {
        uint8x8_t eq = vceq_u8(vld1_u8(p), vget_low_u8(vn));
        total += vaddlv_u8(vshr_n_u8(eq, 7));
        p += 8;
        n -= 8;
    }
    for (int64_t i = 0; i < (n & 7); i++) total += (p[i] == needle);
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

/* ---- Bounded search for either of two target bytes (forward & backward) ---- */
static inline int64_t kp_find_any2_scalar(const uint8_t *p, int64_t n, uint8_t c0, uint8_t c1) {
    for (int64_t i = 0; i < n; i++) {
        uint8_t b = p[i];
        if (b == c0 || b == c1) return i;
    }
    return -1;
}

static inline int64_t kp_last_any2_scalar(const uint8_t *p, int64_t n, uint8_t c0, uint8_t c1) {
    for (int64_t i = n - 1; i >= 0; i--) {
        uint8_t b = p[i];
        if (b == c0 || b == c1) return i;
    }
    return -1;
}

#if defined(__ARM_NEON)
static inline int64_t kp_find_any2_neon(const uint8_t *p, int64_t n, uint8_t c0, uint8_t c1) {
    if (n <= 0) return -1;
    uint8x16_t v0 = vdupq_n_u8(c0);
    uint8x16_t v1 = vdupq_n_u8(c1);
    int64_t i = 0;
    while (i + 16 <= n) {
        uint8x16_t v = vld1q_u8(p + i);
        uint8x16_t hit = vorrq_u8(vceqq_u8(v, v0), vceqq_u8(v, v1));
        uint64_t m = kp_movemask_neon(hit);
        if (m != 0) return i + kp_movemask_first_idx(m);
        i += 16;
    }
    for (; i < n; i++) {
        if (p[i] == c0 || p[i] == c1) return i;
    }
    return -1;
}

static inline int64_t kp_last_any2_neon(const uint8_t *p, int64_t n, uint8_t c0, uint8_t c1) {
    if (n <= 0) return -1;
    uint8x16_t v0 = vdupq_n_u8(c0);
    uint8x16_t v1 = vdupq_n_u8(c1);
    int64_t i = n;
    while (i >= 16) {
        i -= 16;
        uint8x16_t v = vld1q_u8(p + i);
        uint8x16_t hit = vorrq_u8(vceqq_u8(v, v0), vceqq_u8(v, v1));
        uint64_t m = kp_movemask_neon(hit);
        if (m != 0) return i + (15 - (int64_t)(__builtin_clzll(m) >> 2));
    }
    for (int64_t k = i - 1; k >= 0; k--) {
        if (p[k] == c0 || p[k] == c1) return k;
    }
    return -1;
}
#endif

#if defined(__ARM_FEATURE_SVE)
static inline int64_t kp_find_any2_sve(const uint8_t *p, int64_t n, uint8_t c0, uint8_t c1) {
    if (n <= 0) return -1;
    uint64_t i = 0, un = (uint64_t)n;
    svuint8_t v0 = svdup_n_u8(c0), v1 = svdup_n_u8(c1);
    svbool_t pg = svwhilelt_b8(i, un);
    while (svptest_any(svptrue_b8(), pg)) {
        svuint8_t v = svld1_u8(pg, p + i);
        svbool_t hit = svorr_b_z(pg, svcmpeq_u8(pg, v, v0), svcmpeq_u8(pg, v, v1));
        if (svptest_any(pg, hit)) {
            return (int64_t)(i + svcntp_b8(pg, svbrkb_b_z(pg, hit)));
        }
        i += svcntb();
        pg = svwhilelt_b8(i, un);
    }
    return -1;
}

static inline int64_t kp_last_any2_sve(const uint8_t *p, int64_t n, uint8_t c0, uint8_t c1) {
    if (n <= 0) return -1;
    int64_t found = -1;
    uint64_t i = 0, un = (uint64_t)n;
    svuint8_t v0 = svdup_n_u8(c0), v1 = svdup_n_u8(c1);
    svbool_t pg = svwhilelt_b8(i, un);
    while (svptest_any(svptrue_b8(), pg)) {
        svuint8_t v = svld1_u8(pg, p + i);
        svbool_t hit = svorr_b_z(pg, svcmpeq_u8(pg, v, v0), svcmpeq_u8(pg, v, v1));
        if (svptest_any(pg, hit)) {
            svbool_t thru = svbrka_b_z(pg, hit);
            found = (int64_t)(i + svcntp_b8(pg, thru) - 1);
            /* Scan from highest hit via scalar refinement inside matching vector when multiple hits occur. */
            uint64_t span = svcntp_b8(pg, pg);
            for (int64_t k = (int64_t)span - 1; k >= 0; k--) {
                uint8_t b = p[i + (uint64_t)k];
                if (b == c0 || b == c1) { found = (int64_t)(i + (uint64_t)k); break; }
            }
        }
        i += svcntb();
        pg = svwhilelt_b8(i, un);
    }
    return found;
}
#endif

/* ---- ASCII tolower & printable checks ---- */
/* Switches the case of the 26 letters that start at first ('A' lowers, 'a' raises); every other byte is copied. */
static inline void kp_ascii_case_scalar(uint8_t *dst, const uint8_t *src, int64_t n, uint8_t first) {
    for (int64_t i = 0; i < n; i++) {
        uint8_t c = src[i];
        dst[i] = (uint8_t)(c ^ ((uint8_t)(c - first) <= 25u ? 32u : 0u));
    }
}

static inline void kp_ascii_lower_scalar(uint8_t *dst, const uint8_t *src, int64_t n) {
    kp_ascii_case_scalar(dst, src, n, (uint8_t)'A');
}

#if defined(__ARM_NEON)
static inline void kp_ascii_case_neon(uint8_t *dst, const uint8_t *src, int64_t n, uint8_t first) {
    int64_t i = 0;
    uint8x16_t vFirst = vdupq_n_u8(first);
    uint8x16_t vRange = vdupq_n_u8(25u);
    uint8x16_t v32 = vdupq_n_u8(32u);
    for (; i + 16 <= n; i += 16) {
        uint8x16_t v = vld1q_u8(src + i);
        uint8x16_t is_letter = vcleq_u8(vsubq_u8(v, vFirst), vRange);
        vst1q_u8(dst + i, veorq_u8(v, vandq_u8(is_letter, v32)));
    }
    kp_ascii_case_scalar(dst + i, src + i, n - i, first);
}

static inline void kp_ascii_lower_neon(uint8_t *dst, const uint8_t *src, int64_t n) {
    kp_ascii_case_neon(dst, src, n, (uint8_t)'A');
}
#endif

#if defined(__ARM_FEATURE_SVE)
static inline void kp_ascii_case_sve(uint8_t *dst, const uint8_t *src, int64_t n, uint8_t first) {
    if (n <= 0) return;
    uint64_t i = 0, un = (uint64_t)n;
    svuint8_t vFirst = svdup_n_u8(first);
    svbool_t pg = svwhilelt_b8(i, un);
    while (svptest_any(svptrue_b8(), pg)) {
        svuint8_t v = svld1_u8(pg, src + i);
        svbool_t is_letter = svcmple_n_u8(pg, svsub_u8_x(pg, v, vFirst), 25u);
        svst1_u8(pg, dst + i, sveor_n_u8_m(is_letter, v, 32u));
        i += svcntb();
        pg = svwhilelt_b8(i, un);
    }
}

static inline void kp_ascii_lower_sve(uint8_t *dst, const uint8_t *src, int64_t n) {
    kp_ascii_case_sve(dst, src, n, (uint8_t)'A');
}
#endif

static inline int kp_ascii_printable_scalar(const uint8_t *p, int64_t n) {
    for (int64_t i = 0; i < n; i++) {
        if ((unsigned)(p[i] - 0x20u) > (0x7eu - 0x20u)) return 0;
    }
    return 1;
}

#if defined(__ARM_NEON)
static inline int kp_ascii_printable_neon(const uint8_t *p, int64_t n) {
    int64_t i = 0;
    uint8x16_t v20 = vdupq_n_u8(0x20u);
    uint8x16_t vSpan = vdupq_n_u8(0x7eu - 0x20u);
    uint8x16_t bad = vdupq_n_u8(0);
    for (; i + 16 <= n; i += 16) {
        uint8x16_t d = vsubq_u8(vld1q_u8(p + i), v20);
        bad = vorrq_u8(bad, vcgtq_u8(d, vSpan));
    }
    if (vmaxvq_u8(bad) != 0) return 0;
    for (; i < n; i++) {
        if ((unsigned)(p[i] - 0x20u) > (0x7eu - 0x20u)) return 0;
    }
    return 1;
}
#endif

#if defined(__ARM_FEATURE_SVE)
static inline int kp_ascii_printable_sve(const uint8_t *p, int64_t n) {
    if (n <= 0) return 1;
    uint64_t i = 0, un = (uint64_t)n;
    svuint8_t v20 = svdup_n_u8(0x20u);
    svbool_t pg = svwhilelt_b8(i, un);
    while (svptest_any(svptrue_b8(), pg)) {
        svuint8_t d = svsub_u8_x(pg, svld1_u8(pg, p + i), v20);
        if (svptest_any(pg, svcmpgt_n_u8(pg, d, 0x7eu - 0x20u))) return 0;
        i += svcntb();
        pg = svwhilelt_b8(i, un);
    }
    return 1;
}
#endif

/* ---- Stream compaction / filter copy (keep bytes != drop, return kept length) ---- */
static inline int64_t kp_compress_filter_eq_scalar(
    uint8_t *dst, const uint8_t *src, int64_t n, uint8_t drop
) {
    int64_t out = 0;
    for (int64_t i = 0; i < n; i++) {
        uint8_t b = src[i];
        if (b != drop) dst[out++] = b;
    }
    return out;
}

#if defined(__ARM_NEON)
/* Nibble-mask LUT compaction via NEON vtbl1_u8 (PROT_NONE safe: out <= i ensures out+4 <= n per quad). */
static inline int64_t kp_compress_filter_eq_neon(
    uint8_t *dst, const uint8_t *src, int64_t n, uint8_t drop
) {
    static const uint8_t kp_nib_perm[16][4] = {
        {0x80,0x80,0x80,0x80}, {0,0x80,0x80,0x80}, {1,0x80,0x80,0x80}, {0,1,0x80,0x80},
        {2,0x80,0x80,0x80},    {0,2,0x80,0x80},    {1,2,0x80,0x80},    {0,1,2,0x80},
        {3,0x80,0x80,0x80},    {0,3,0x80,0x80},    {1,3,0x80,0x80},    {0,1,3,0x80},
        {2,3,0x80,0x80},       {0,2,3,0x80},       {1,2,3,0x80},       {0,1,2,3},
    };
    static const uint8_t kp_nib_cnt[16] = {0,1,1,2,1,2,2,3,1,2,2,3,2,3,3,4};
    int64_t i = 0, out = 0;
    uint8x16_t vdrop = vdupq_n_u8(drop);
    while (i + 16 <= n) {
        uint8x16_t v = vld1q_u8(src + i);
        uint8x16_t keep = vmvnq_u8(vceqq_u8(v, vdrop));
        uint64_t m = kp_movemask_neon(keep);
        if (m == ~0ULL) {
            vst1q_u8(dst + out, v);
            out += 16;
            i += 16;
            continue;
        }
        if (m != 0ULL) {
            uint8x8_t lo = vget_low_u8(v);
            uint8x8_t hi = vget_high_u8(v);
            uint32_t q0 = (uint32_t)(((m >> 3) & 1u) | (((m >> 7) & 1u) << 1) | (((m >> 11) & 1u) << 2) | (((m >> 15) & 1u) << 3));
            uint32_t q1 = (uint32_t)(((m >> 19) & 1u) | (((m >> 23) & 1u) << 1) | (((m >> 27) & 1u) << 2) | (((m >> 31) & 1u) << 3));
            uint32_t q2 = (uint32_t)(((m >> 35) & 1u) | (((m >> 39) & 1u) << 1) | (((m >> 43) & 1u) << 2) | (((m >> 47) & 1u) << 3));
            uint32_t q3 = (uint32_t)(((m >> 51) & 1u) | (((m >> 55) & 1u) << 1) | (((m >> 59) & 1u) << 2) | (((m >> 63) & 1u) << 3));
            uint32_t p0, p1, p2, p3;
            __builtin_memcpy(&p0, kp_nib_perm[q0], 4);
            __builtin_memcpy(&p1, kp_nib_perm[q1], 4);
            __builtin_memcpy(&p2, kp_nib_perm[q2], 4);
            __builtin_memcpy(&p3, kp_nib_perm[q3], 4);
            p1 += 0x04040404u;
            p3 += 0x04040404u;
            uint64_t plo = (uint64_t)p0 | ((uint64_t)p1 << 32);
            uint64_t phi = (uint64_t)p2 | ((uint64_t)p3 << 32);
            uint8x8_t rlo = vtbl1_u8(lo, vreinterpret_u8_u64(vdup_n_u64(plo)));
            uint8x8_t rhi = vtbl1_u8(hi, vreinterpret_u8_u64(vdup_n_u64(phi)));
            uint32_t c0 = kp_nib_cnt[q0], c1 = kp_nib_cnt[q1], c2 = kp_nib_cnt[q2], c3 = kp_nib_cnt[q3];
            uint32_t w0 = vget_lane_u32(vreinterpret_u32_u8(rlo), 0);
            uint32_t w1 = vget_lane_u32(vreinterpret_u32_u8(rlo), 1);
            uint32_t w2 = vget_lane_u32(vreinterpret_u32_u8(rhi), 0);
            uint32_t w3 = vget_lane_u32(vreinterpret_u32_u8(rhi), 1);
            __builtin_memcpy(dst + out, &w0, 4); out += c0;
            __builtin_memcpy(dst + out, &w1, 4); out += c1;
            __builtin_memcpy(dst + out, &w2, 4); out += c2;
            __builtin_memcpy(dst + out, &w3, 4); out += c3;
        }
        i += 16;
    }
    for (; i < n; i++) {
        uint8_t b = src[i];
        if (b != drop) dst[out++] = b;
    }
    return out;
}
#endif

#if defined(__ARM_FEATURE_SVE)
/* SVE1 lacks 8-bit svcompact_u8: widen loaded bytes to u32, svcompact_u32, narrow-store active tail. */
static inline int64_t kp_compress_filter_eq_sve(
    uint8_t *dst, const uint8_t *src, int64_t n, uint8_t drop
) {
    if (n <= 0) return 0;
    uint64_t i = 0, out = 0, un = (uint64_t)n;
    svbool_t pg = svwhilelt_b32(i, un);
    while (svptest_any(svptrue_b32(), pg)) {
        svuint32_t v = svld1ub_u32(pg, src + i);
        svbool_t keep = svcmpne_n_u32(pg, v, (uint32_t)drop);
        svuint32_t comp = svcompact_u32(keep, v);
        uint64_t cnt = svcntp_b32(pg, keep);
        svst1b_u32(svwhilelt_b32((uint64_t)0, cnt), dst + out, comp);
        out += cnt;
        i += svcntw();
        pg = svwhilelt_b32(i, un);
    }
    return (int64_t)out;
}
#endif

#endif /* KUNPENG_SIMD_SCAN_OPS_H */
