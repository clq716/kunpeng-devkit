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

/* Bounded first-difference (common prefix length) — scalar 8B+4B + ctzll (RBIT+CLZ). */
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
    if (i + 4 <= n) {
        uint32_t va, vb;
        __builtin_memcpy(&va, a + i, 4);
        __builtin_memcpy(&vb, b + i, 4);
        uint32_t diff = va ^ vb;
        if (diff != 0) {
            return i + (__builtin_ctz(diff) >> 3);
        }
        i += 4;
    }
    while (i < n && a[i] == b[i]) {
        i++;
    }
    return i;
}

#if defined(__ARM_NEON)
/* 8B scalar GPR fast head avoids FP->GPR fmov latency on short matches before 16B NEON loop. */
static inline int64_t kp_match_len_neon(const uint8_t *a, const uint8_t *b, int64_t n) {
    int64_t i = 0;
    if (n >= 8) {
        uint64_t va, vb;
        __builtin_memcpy(&va, a, 8);
        __builtin_memcpy(&vb, b, 8);
        uint64_t diff = va ^ vb;
        if (diff != 0) {
            return __builtin_ctzll(diff) >> 3;
        }
        i = 8;
    }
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
/* VLA SVE bounded common-prefix scan with guard-page-safe 8B scalar GPR fast head. */
static inline int64_t kp_match_len_sve(const uint8_t *a, const uint8_t *b, int64_t n) {
    if (n <= 0) return 0;
    uint64_t i = 0;
    uint64_t un = (uint64_t)n;
    if (un >= 8) {
        uint64_t va, vb;
        __builtin_memcpy(&va, a, 8);
        __builtin_memcpy(&vb, b, 8);
        uint64_t diff = va ^ vb;
        if (diff != 0) {
            return (int64_t)(__builtin_ctzll(diff) >> 3);
        }
        i = 8;
    }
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

/* Compact 16-byte fast copy for bounded short tokens inside register-tight hot loops. */
static inline __attribute__((always_inline)) void kp_copy16_fast(uint8_t *dst, const uint8_t *src) {
#if defined(__ARM_NEON)
    vst1q_u8(dst, vld1q_u8(src));
#else
    uint64_t w0, w1;
    __builtin_memcpy(&w0, src, 8);
    __builtin_memcpy(&w1, src + 8, 8);
    __builtin_memcpy(dst, &w0, 8);
    __builtin_memcpy(dst + 8, &w1, 8);
#endif
}

/* Exact overlapping LZ77 copy: copies `length` bytes from `dst - offset` to `dst`.
 * Safe for offset == 1 (RLE broadcast), 1 < offset < 16 (doubling), and offset >= 16.
 * Never writes past dst + length (strict exact-length variant).
 * WARNING: Keep variable-length copy/overlap helpers static inline (NEVER force `always_inline`)
 * inside multi-state decoder loops to avoid >4KB I-cache bloat & >128B stack spill.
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

/* Non-overlapping bulk copy via NEON (zero external runtime.memmove calls). */
static inline void kp_copy_nonoverlap_neon(uint8_t *dst, const uint8_t *src, int64_t length) {
    int64_t i = 0;
#if defined(__ARM_NEON)
    while (i + 64 <= length) {
        uint8x16_t v0 = vld1q_u8(src + i);
        uint8x16_t v1 = vld1q_u8(src + i + 16);
        uint8x16_t v2 = vld1q_u8(src + i + 32);
        uint8x16_t v3 = vld1q_u8(src + i + 48);
        vst1q_u8(dst + i, v0);
        vst1q_u8(dst + i + 16, v1);
        vst1q_u8(dst + i + 32, v2);
        vst1q_u8(dst + i + 48, v3);
        i += 64;
    }
    while (i + 16 <= length) {
        vst1q_u8(dst + i, vld1q_u8(src + i));
        i += 16;
    }
#endif
    while (i + 8 <= length) {
        uint64_t w;
        __builtin_memcpy(&w, src + i, 8);
        __builtin_memcpy(dst + i, &w, 8);
        i += 8;
    }
    while (i < length) {
        dst[i] = src[i];
        i++;
    }
}

#if defined(__ARM_FEATURE_SVE)
/* Non-overlapping bulk copy via VLA SVE predicated loop (zero over-read/write). */
static inline void kp_copy_nonoverlap_sve(uint8_t *dst, const uint8_t *src, int64_t length) {
    if (length <= 0) return;
    uint64_t i = 0;
    uint64_t un = (uint64_t)length;
    svbool_t pg = svwhilelt_b8(i, un);
    while (svptest_any(svptrue_b8(), pg)) {
        svst1_u8(pg, dst + i, svld1_u8(pg, src + i));
        i += svcntb();
        pg = svwhilelt_b8(i, un);
    }
}
#endif

/* Wild 16-byte stepped match copy for unsafe fast paths guaranteed to have
 * >= 16 bytes of writable output tail slack (e.g. compressedBlockOverAlloc).
 */
static inline void kp_match_copy_wild16(uint8_t *dst, int64_t offset, int64_t length) {
    if (length <= 0 || offset <= 0) return;
    if (offset < 16) {
        kp_match_copy_exact(dst, offset, length);
        return;
    }
    const uint8_t *src = dst - offset;
#if defined(__ARM_NEON)
    int64_t i = 0;
    do {
        vst1q_u8(dst + i, vld1q_u8(src + i));
        i += 16;
    } while (i < length);
#else
    kp_match_copy_exact(dst, offset, length);
#endif
}

#endif /* KUNPENG_MATCH_OPS_H */
