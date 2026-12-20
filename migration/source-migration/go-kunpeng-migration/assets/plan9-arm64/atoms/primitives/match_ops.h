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

/* Count trailing zero bytes, including a full word for zero. This is the
 * byte index of the first nonzero byte in little-endian address order.
 * TZCNT followed by a shift by 3, with no outgoing condition codes.
 * The scan value never has its sign bit set, so SAR and SHR agree. */
static inline uint32_t kp_first_byte32(uint32_t v) {
    return v ? (uint32_t)__builtin_ctz(v) >> 3 : 4;
}

static inline uint64_t kp_first_byte64(uint64_t v) {
    return v ? (uint64_t)__builtin_ctzll(v) >> 3 : 8;
}

/* Bounded first-difference (common prefix length) — scalar 8B+4B + ctzll (RBIT+CLZ). */
static inline int64_t kp_match_len_scalar(const uint8_t *a, const uint8_t *b, int64_t n) {
    int64_t i = 0;
    while (i + 8 <= n) {
        uint64_t va, vb;
        __builtin_memcpy(&va, a + i, 8);
        __builtin_memcpy(&vb, b + i, 8);
        uint64_t diff = va ^ vb;
        if (diff != 0) {
            return i + kp_first_byte64(diff);
        }
        i += 8;
    }
    if (i + 4 <= n) {
        uint32_t va, vb;
        __builtin_memcpy(&va, a + i, 4);
        __builtin_memcpy(&vb, b + i, 4);
        uint32_t diff = va ^ vb;
        if (diff != 0) {
            return i + kp_first_byte32(diff);
        }
        i += 4;
    }
    while (i < n && a[i] == b[i]) {
        i++;
    }
    return i;
}

#if defined(__ARM_NEON)
/* Start 16B NEON loop aligned at offset 0 (an 8-byte scalar head shifts 16B loads across cache-line boundaries and regresses >=32B inputs on Kunpeng ARM64 cores). */
static inline int64_t kp_match_len_neon(const uint8_t *a, const uint8_t *b, int64_t n) {
    int64_t i = 0;
    while (i + 16 <= n) {
        uint8x16_t va = vld1q_u8(a + i);
        uint8x16_t vb = vld1q_u8(b + i);
        uint8x16_t neq = veorq_u8(va, vb);
        uint64x2_t neq64 = vreinterpretq_u64_u8(neq);
        uint64_t lo = vgetq_lane_u64(neq64, 0);
        if (lo != 0) {
            return i + kp_first_byte64(lo);
        }
        uint64_t hi = vgetq_lane_u64(neq64, 1);
        if (hi != 0) {
            return i + 8 + kp_first_byte64(hi);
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
            return (int64_t)kp_first_byte64(diff);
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
 * Tiers: offset == 1 (RLE broadcast), 2..15 (in-place period expansion to >= 8/16
 * bytes, then 8/16-byte moves; never reads unwritten output), offset >= 16
 * (16-byte vector moves + 8-byte tail), plus an overlapping-ends fast path for
 * short (<= 16B) copies at offset >= 16. Never writes past dst + length
 * (strict exact-length variant).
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
        /* Short copy (<= 16B): two overlapping loads/stores cover it without loops. */
        if (length <= 16) {
            if (length >= 8) {
                uint64_t a, b;
                __builtin_memcpy(&a, src, 8);
                __builtin_memcpy(&b, src + length - 8, 8);
                __builtin_memcpy(dst, &a, 8);
                __builtin_memcpy(dst + length - 8, &b, 8);
            } else if (length >= 4) {
                uint32_t a, b;
                __builtin_memcpy(&a, src, 4);
                __builtin_memcpy(&b, src + length - 4, 4);
                __builtin_memcpy(dst, &a, 4);
                __builtin_memcpy(dst + length - 4, &b, 4);
            } else if (length >= 2) {
                uint16_t a, b;
                __builtin_memcpy(&a, src, 2);
                __builtin_memcpy(&b, src + length - 2, 2);
                __builtin_memcpy(dst, &a, 2);
                __builtin_memcpy(dst + length - 2, &b, 2);
            } else {
                dst[0] = src[0];
            }
            return;
        }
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
    /* Small overlap 2..15: seed from history, double the written span in place
     * until the period e >= 8 (16 with NEON), then bulk moves at distance e.
     * Every load stays behind the write frontier because e >= 8/16.
     * Short copies stay on the byte loop: tier dispatch costs more than <=16 stores. */
    if (length <= 16) {
        for (int64_t k = 0; k < length; k++) dst[k] = src[k];
        return;
    }
    int64_t first = (length < offset) ? length : offset;
    for (int64_t k = 0; k < first; k++) dst[k] = src[k];
    if (first >= length) return;
    int64_t e = offset;
#if defined(__ARM_NEON)
    while (e < 16 && e < length) {
        int64_t chunk = (length - e < e) ? (length - e) : e;
        for (int64_t k = 0; k < chunk; k++) dst[e + k] = dst[k];
        e += chunk;
    }
#else
    while (e < 8 && e < length) {
        int64_t chunk = (length - e < e) ? (length - e) : e;
        for (int64_t k = 0; k < chunk; k++) dst[e + k] = dst[k];
        e += chunk;
    }
#endif
    int64_t i = e;
#if defined(__ARM_NEON)
    for (; i + 16 <= length; i += 16) {
        vst1q_u8(dst + i, vld1q_u8(dst + i - e));
    }
#endif
    for (; i + 8 <= length; i += 8) {
        uint64_t w;
        __builtin_memcpy(&w, dst + i - e, 8);
        __builtin_memcpy(dst + i, &w, 8);
    }
    for (; i < length; i++) dst[i] = dst[i - e];
}

/* Small-offset (2..15B) NEON TBL match expansion (replaces x86 PSHUFB period expand).
 * Reads only written bytes in [dst - offset, dst) and stores exact-length output.
 */
static inline void kp_match_expand_small_neon(uint8_t *dst, int64_t offset, int64_t length) {
    if (length <= 0 || offset <= 0) return;
    if (offset == 1 || offset >= 16 || length <= 16) {
        kp_match_copy_exact(dst, offset, length);
        return;
    }
    const uint8_t *src = dst - offset;
    int64_t first = (length < offset) ? length : offset;
    for (int64_t k = 0; k < first; k++) dst[k] = src[k];
    if (first >= length) return;
#if defined(__ARM_NEON)
    uint8_t seed[16];
    uint8_t perm[16];
    int64_t rem = 16;
    while (rem >= offset) rem -= offset;
    for (int64_t j = 0, sp = 0, pp = rem; j < 16; j++) {
        seed[j] = dst[sp];
        perm[j] = (uint8_t)pp;
        sp++;
        if (sp == offset) sp = 0;
        pp++;
        if (pp == offset) pp = 0;
    }
    uint8x16_t pat = vld1q_u8(seed);
    uint8x16_t vperm = vld1q_u8(perm);
    int64_t i = 0;
    for (; i + 16 <= length; i += 16) {
        vst1q_u8(dst + i, pat);
        pat = vqtbl1q_u8(pat, vperm);
    }
    if (i < length) {
        uint8_t tail_buf[16];
        vst1q_u8(tail_buf, pat);
        for (int64_t k = 0; i + k < length; k++) {
            dst[i + k] = tail_buf[k];
        }
    }
#else
    kp_match_copy_exact(dst, offset, length);
#endif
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

/* Wild 16-byte stepped non-overlapping copy for unsafe fast paths guaranteed to
 * have >= 16 bytes of readable src slack and writable dst tail slack.
 */
static inline void kp_copy_wild16(uint8_t *dst, const uint8_t *src, int64_t length) {
    if (length <= 0) return;
#if defined(__ARM_NEON)
    int64_t i = 0;
    if (length <= 16) {
        vst1q_u8(dst, vld1q_u8(src));
        return;
    }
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
    while (i < length) {
        vst1q_u8(dst + i, vld1q_u8(src + i));
        i += 16;
    }
#else
    kp_copy_nonoverlap_neon(dst, src, length);
#endif
}

/* Wild 16-byte stepped match copy for unsafe fast paths guaranteed to have
 * >= 16 bytes of writable output tail slack (e.g. overrun block slack).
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
    if (offset >= 64) {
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
    }
    while (i < length) {
        vst1q_u8(dst + i, vld1q_u8(src + i));
        i += 16;
    }
#else
    kp_match_copy_exact(dst, offset, length);
#endif
}

/* Bulk u32 table zeroing (64B unrolled NEON / predicated SVE) for hash-encoder entry clear. */
static inline void kp_zero_table_u32_scalar(uint32_t *tbl, int64_t count) {
    for (int64_t i = 0; i < count; i++) {
        tbl[i] = 0;
    }
}

#if defined(__ARM_NEON)
static inline void kp_zero_table_u32_neon(uint32_t *tbl, int64_t count) {
    int64_t i = 0;
    uint32x4_t z = vdupq_n_u32(0);
    for (; i + 16 <= count; i += 16) {
        vst1q_u32(tbl + i, z);
        vst1q_u32(tbl + i + 4, z);
        vst1q_u32(tbl + i + 8, z);
        vst1q_u32(tbl + i + 12, z);
    }
    for (; i + 4 <= count; i += 4) {
        vst1q_u32(tbl + i, z);
    }
    for (; i < count; i++) {
        tbl[i] = 0;
    }
}
#endif

#if defined(__ARM_FEATURE_SVE)
static inline void kp_zero_table_u32_sve(uint32_t *tbl, int64_t count) {
    if (count <= 0) return;
    uint64_t i = 0, un = (uint64_t)count;
    svuint32_t z = svdup_n_u32(0);
    svbool_t pg = svwhilelt_b32(i, un);
    while (svptest_any(svptrue_b32(), pg)) {
        svst1_u32(pg, tbl + i, z);
        i += svcntw();
        pg = svwhilelt_b32(i, un);
    }
}
#endif

#endif /* KUNPENG_MATCH_OPS_H */
