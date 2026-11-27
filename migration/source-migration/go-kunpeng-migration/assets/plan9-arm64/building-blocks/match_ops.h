/* Freestanding ARM64 match-length & overlapping LZ77 match-copy micro-kernels.
 * SPDX-License-Identifier: MulanPSL-2.0
 */
#ifndef KUNPENG_MATCH_OPS_H
#define KUNPENG_MATCH_OPS_H

#include <stdint.h>
#if defined(__ARM_NEON)
#include <arm_neon.h>
#endif
#if defined(__ARM_FEATURE_SVE)
#include <arm_sve.h>
#endif

/* Bounded first-difference (common prefix length) — scalar 8B-word + ctzll (RBIT+CLZ). */
static inline int64_t kp_match_len_scalar(const uint8_t *a, const uint8_t *b, int64_t n) {
    int64_t i = 0;
    while (i + 8 <= n) {
        uint64_t va, vb;
        __builtin_memcpy(&va, a + i, 8);
        __builtin_memcpy(&vb, b + i, 8);
        uint64_t diff = va ^ vb;
        if (diff != 0) {
            return i + (__builtin_ctzll(diff) >> 3);
        }
        i += 8;
    }
    while (i < n && a[i] == b[i]) {
        i++;
    }
    return i;
}

#if defined(__ARM_NEON)
static inline int64_t kp_match_len_neon(const uint8_t *a, const uint8_t *b, int64_t n) {
    int64_t i = 0;
    while (i + 16 <= n) {
        uint8x16_t va = vld1q_u8(a + i);
        uint8x16_t vb = vld1q_u8(b + i);
        uint8x16_t neq = veorq_u8(va, vb);
        uint64x2_t neq64 = vreinterpretq_u64_u8(neq);
        uint64_t lo = vgetq_lane_u64(neq64, 0);
        if (lo != 0) {
            return i + (__builtin_ctzll(lo) >> 3);
        }
        uint64_t hi = vgetq_lane_u64(neq64, 1);
        if (hi != 0) {
            return i + 8 + (__builtin_ctzll(hi) >> 3);
        }
        i += 16;
    }
    return i + kp_match_len_scalar(a + i, b + i, n - i);
}
#endif

#if defined(__ARM_FEATURE_SVE)
/* VLA SVE bounded common-prefix scan: zero over-read past n (guard-page safe). */
static inline int64_t kp_match_len_sve(const uint8_t *a, const uint8_t *b, int64_t n) {
    if (n <= 0) return 0;
    uint64_t i = 0;
    uint64_t un = (uint64_t)n;
    svbool_t pg = svwhilelt_b8(i, un);
    while (svptest_any(svptrue_b8(), pg)) {
        svuint8_t va = svld1_u8(pg, a + i);
        svuint8_t vb = svld1_u8(pg, b + i);
        svbool_t neq = svcmpne_u8(pg, va, vb);
        if (svptest_any(pg, neq)) {
            svbool_t before = svbrkb_b_z(pg, neq);
            return (int64_t)(i + svcntp_b8(pg, before));
        }
        i += svcntb();
        pg = svwhilelt_b8(i, un);
    }
    return n;
}
#endif

/* Exact overlapping LZ77 copy: copies `length` bytes from `dst - offset` to `dst`.
 * Safe for offset == 1 (RLE broadcast), 1 < offset < 16 (doubling), and offset >= 16.
 * Never writes past dst + length (strict exact-length variant).
 */
static inline void kp_match_copy_exact(uint8_t *dst, int64_t offset, int64_t length) {
    if (length <= 0 || offset <= 0) return;
    const uint8_t *src = dst - offset;
    if (offset == 1) {
        uint8_t c = *src;
        int64_t i = 0;
#if defined(__ARM_NEON)
        uint8x16_t v = vdupq_n_u8(c);
        for (; i + 16 <= length; i += 16) {
            vst1q_u8(dst + i, v);
        }
#endif
        for (; i < length; i++) dst[i] = c;
        return;
    }
    if (offset >= 16) {
        int64_t i = 0;
#if defined(__ARM_NEON)
        for (; i + 16 <= length; i += 16) {
            vst1q_u8(dst + i, vld1q_u8(src + i));
        }
#endif
        for (; i + 8 <= length; i += 8) {
            uint64_t w;
            __builtin_memcpy(&w, src + i, 8);
            __builtin_memcpy(dst + i, &w, 8);
        }
        for (; i < length; i++) dst[i] = src[i];
        return;
    }
    /* Small overlap 2..15: byte-exact safe loop */
    for (int64_t i = 0; i < length; i++) {
        dst[i] = src[i];
    }
}

#endif /* KUNPENG_MATCH_OPS_H */
