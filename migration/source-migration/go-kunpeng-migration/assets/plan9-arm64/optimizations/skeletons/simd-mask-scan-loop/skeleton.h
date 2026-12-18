/* Mask-driven byte scanning & parser loop skeleton (replaces x86 PMOVMSKB loops).
 * Uses NEON kp_nibble_mask_neon (SHRN 4-bit/lane) or SVE predicated svbrkb/svcntp.
 * SPDX-License-Identifier: MulanPSL-2.0
 */
#ifndef KUNPENG_TEMPLATE_SIMD_MASK_SCAN_LOOP_H
#define KUNPENG_TEMPLATE_SIMD_MASK_SCAN_LOOP_H

#include <stdint.h>
#include "simd_scan_ops.h"

#if defined(__ARM_NEON)
/* First match of (byte == a || byte == b || byte < limit), or n.
 * high is 1 iff a byte strictly before that position has its high bit set.
 * Requires n >= 0 and an exact readable span of n bytes. */
typedef struct {
    int64_t index;
    uint64_t high;
} kp_scan_prefix_result;

static inline kp_scan_prefix_result kp_mask_scan_first2_or_lt_neon(
    const uint8_t *p, int64_t n, uint8_t a, uint8_t b, uint8_t limit
) {
    if (n < 32) {
        uint8_t seen = 0;
        int64_t i = 0;
        for (; i < n; ++i) {
            uint8_t c = p[i];
            if (c == a || c == b || c < limit) break;
            seen |= c;
        }
        return (kp_scan_prefix_result){i, seen >> 7};
    }
    uint8x16_t seen = vdupq_n_u8(0);
    const int64_t last = n - 32;
    for (int64_t off = 0; ; ) {
        uint8x16_t x = vld1q_u8(p + off);
        uint8x16_t y = vld1q_u8(p + off + 16);
        uint8x16_t mx = vorrq_u8(vcltq_u8(x, vdupq_n_u8(limit)),
            vorrq_u8(vceqq_u8(x, vdupq_n_u8(a)), vceqq_u8(x, vdupq_n_u8(b))));
        uint8x16_t my = vorrq_u8(vcltq_u8(y, vdupq_n_u8(limit)),
            vorrq_u8(vceqq_u8(y, vdupq_n_u8(a)), vceqq_u8(y, vdupq_n_u8(b))));
        if (vmaxvq_u8(vorrq_u8(mx, my))) {
            uint64_t hits = kp_nibble_mask_neon(mx);
            if (!hits) {
                hits = kp_nibble_mask_neon(my);
                seen = vorrq_u8(seen, x);
                x = y;
                off += 16;
            }
            int lane = kp_movemask_first_idx(hits);
            uint64_t high = kp_nibble_mask_neon(vcgeq_u8(x, vdupq_n_u8(128)));
            uint64_t before = (UINT64_C(1) << (lane * 4)) - 1;
            return (kp_scan_prefix_result){off + lane, (vmaxvq_u8(seen) >> 7) | !!(high & before)};
        }
        seen = vorrq_u8(seen, vorrq_u8(x, y));
        if (off == last) return (kp_scan_prefix_result){n, vmaxvq_u8(seen) >> 7};
        /* Overlap only a previously checked, match-free prefix. OR is idempotent. */
        off = off + 32 < last ? off + 32 : last;
    }
}
#endif

/* Find first byte strictly below hi_excl (e.g. control bytes < 0x20). */
static inline int64_t kp_mask_scan_first_lt(const uint8_t *p, int64_t n, uint8_t hi_excl) {
    if (n <= 0) return -1;
#if defined(__ARM_FEATURE_SVE)
    uint64_t i = 0, un = (uint64_t)n;
    svbool_t pg = svwhilelt_b8(i, un);
    while (svptest_any(svptrue_b8(), pg)) {
        svbool_t hit = svcmplt_n_u8(pg, svld1_u8(pg, p + i), hi_excl);
        if (svptest_any(pg, hit)) {
            return (int64_t)(i + svcntp_b8(pg, svbrkb_b_z(pg, hit)));
        }
        i += svcntb();
        pg = svwhilelt_b8(i, un);
    }
    return -1;
#elif defined(__ARM_NEON)
    int64_t i = 0;
    uint8x16_t vhi = vdupq_n_u8(hi_excl);
    while (i + 16 <= n) {
        uint8x16_t lt = vcltq_u8(vld1q_u8(p + i), vhi);
        uint64_t m = kp_nibble_mask_neon(lt);
        if (m != 0) return i + kp_movemask_first_idx(m);
        i += 16;
    }
    for (; i < n; i++) {
        if (p[i] < hi_excl) return i;
    }
    return -1;
#else
    for (int64_t i = 0; i < n; i++) {
        if (p[i] < hi_excl) return i;
    }
    return -1;
#endif
}

/* Count bytes matching range [lo, hi] via NEON/SVE without scalar branches inside hot loop. */
static inline int64_t kp_mask_count_range(const uint8_t *p, int64_t n, uint8_t lo, uint8_t hi) {
    if (n <= 0) return 0;
#if defined(__ARM_FEATURE_SVE)
    uint64_t i = 0, un = (uint64_t)n, total = 0;
    uint8_t span = (uint8_t)(hi - lo);
    svuint8_t vlo = svdup_n_u8(lo);
    svbool_t pg = svwhilelt_b8(i, un);
    while (svptest_any(svptrue_b8(), pg)) {
        svuint8_t d = svsub_u8_x(pg, svld1_u8(pg, p + i), vlo);
        total += svcntp_b8(pg, svcmple_n_u8(pg, d, span));
        i += svcntb();
        pg = svwhilelt_b8(i, un);
    }
    return (int64_t)total;
#elif defined(__ARM_NEON)
    int64_t i = 0, total = 0;
    uint8x16_t vlo = vdupq_n_u8(lo);
    uint8x16_t vspan = vdupq_n_u8((uint8_t)(hi - lo));
    while (i + 16 <= n) {
        uint8x16_t acc = vdupq_n_u8(0);
        int rounds = 0;
        while (i + 16 <= n && rounds < 255) {
            uint8x16_t d = vsubq_u8(vld1q_u8(p + i), vlo);
            acc = vsubq_u8(acc, vcleq_u8(d, vspan));
            i += 16;
            rounds++;
        }
        total += (int64_t)vaddlvq_u8(acc);
    }
    for (; i < n; i++) {
        if (p[i] >= lo && p[i] <= hi) total++;
    }
    return total;
#else
    int64_t total = 0;
    for (int64_t i = 0; i < n; i++) {
        if (p[i] >= lo && p[i] <= hi) total++;
    }
    return total;
#endif
}

#endif /* KUNPENG_TEMPLATE_SIMD_MASK_SCAN_LOOP_H */
