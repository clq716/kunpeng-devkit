/* Freestanding ARM64 codec, large-LUT transform, byte-swap, prefix-sum, bitunpack & interleave blocks.
 * Zero over-read past slice length (PROT_NONE guard-page safe).
 * SPDX-License-Identifier: MulanPSL-2.0
 */
#ifndef KUNPENG_CODEC_OPS_H
#define KUNPENG_CODEC_OPS_H

#include <stdint.h>
#if defined(__ARM_NEON)
#include <arm_neon.h>
#endif
#if defined(__ARM_FEATURE_SVE)
#include <arm_sve.h>
#endif

#if defined(__ARM_NEON)
/* Multi-register NEON table lookup helpers (32B / 64B LUTs surpass x86 16B PSHUFB). */
static inline uint8x16_t kp_tbl32_neon(uint8x16x2_t tbl, uint8x16_t idx) {
    return vqtbl2q_u8(tbl, idx);
}

static inline uint8x16_t kp_tbl64_neon(uint8x16x4_t tbl, uint8x16_t idx) {
    return vqtbl4q_u8(tbl, idx);
}
#endif

/* ---- 32-bit and 64-bit byte-order reversal (endian conversion) ---- */
static inline uint32_t kp_bswap32_word(uint32_t v) {
    return __builtin_bswap32(v);
}

static inline uint64_t kp_bswap64_word(uint64_t v) {
    return __builtin_bswap64(v);
}

static inline void kp_bswap32_scalar(uint32_t *dst, const uint32_t *src, int64_t n) {
    for (int64_t i = 0; i < n; i++) {
        dst[i] = kp_bswap32_word(src[i]);
    }
}

static inline void kp_bswap64_scalar(uint64_t *dst, const uint64_t *src, int64_t n) {
    for (int64_t i = 0; i < n; i++) {
        dst[i] = kp_bswap64_word(src[i]);
    }
}

#if defined(__ARM_NEON)
static inline void kp_bswap32_neon(uint32_t *dst, const uint32_t *src, int64_t n) {
    int64_t i = 0;
    for (; i + 16 <= n; i += 16) {
        uint8x16_t r0 = vrev32q_u8(vreinterpretq_u8_u32(vld1q_u32(src + i)));
        uint8x16_t r1 = vrev32q_u8(vreinterpretq_u8_u32(vld1q_u32(src + i + 4)));
        uint8x16_t r2 = vrev32q_u8(vreinterpretq_u8_u32(vld1q_u32(src + i + 8)));
        uint8x16_t r3 = vrev32q_u8(vreinterpretq_u8_u32(vld1q_u32(src + i + 12)));
        vst1q_u32(dst + i, vreinterpretq_u32_u8(r0));
        vst1q_u32(dst + i + 4, vreinterpretq_u32_u8(r1));
        vst1q_u32(dst + i + 8, vreinterpretq_u32_u8(r2));
        vst1q_u32(dst + i + 12, vreinterpretq_u32_u8(r3));
    }
    for (; i + 4 <= n; i += 4) {
        uint8x16_t r = vrev32q_u8(vreinterpretq_u8_u32(vld1q_u32(src + i)));
        vst1q_u32(dst + i, vreinterpretq_u32_u8(r));
    }
    for (; i < n; i++) {
        dst[i] = __builtin_bswap32(src[i]);
    }
}

static inline void kp_bswap64_neon(uint64_t *dst, const uint64_t *src, int64_t n) {
    int64_t i = 0;
    for (; i + 8 <= n; i += 8) {
        uint8x16_t r0 = vrev64q_u8(vreinterpretq_u8_u64(vld1q_u64(src + i)));
        uint8x16_t r1 = vrev64q_u8(vreinterpretq_u8_u64(vld1q_u64(src + i + 2)));
        uint8x16_t r2 = vrev64q_u8(vreinterpretq_u8_u64(vld1q_u64(src + i + 4)));
        uint8x16_t r3 = vrev64q_u8(vreinterpretq_u8_u64(vld1q_u64(src + i + 6)));
        vst1q_u64(dst + i, vreinterpretq_u64_u8(r0));
        vst1q_u64(dst + i + 2, vreinterpretq_u64_u8(r1));
        vst1q_u64(dst + i + 4, vreinterpretq_u64_u8(r2));
        vst1q_u64(dst + i + 6, vreinterpretq_u64_u8(r3));
    }
    for (; i + 2 <= n; i += 2) {
        uint8x16_t r = vrev64q_u8(vreinterpretq_u8_u64(vld1q_u64(src + i)));
        vst1q_u64(dst + i, vreinterpretq_u64_u8(r));
    }
    for (; i < n; i++) {
        dst[i] = __builtin_bswap64(src[i]);
    }
}
#endif

#if defined(__ARM_FEATURE_SVE)
static inline void kp_bswap32_sve(uint32_t *dst, const uint32_t *src, int64_t n) {
    if (n <= 0) return;
    uint64_t i = 0, un = (uint64_t)n;
    svbool_t pg = svwhilelt_b32(i, un);
    while (svptest_any(svptrue_b32(), pg)) {
        svst1_u32(pg, dst + i, svrevb_u32_x(pg, svld1_u32(pg, src + i)));
        i += svcntw();
        pg = svwhilelt_b32(i, un);
    }
}

static inline void kp_bswap64_sve(uint64_t *dst, const uint64_t *src, int64_t n) {
    if (n <= 0) return;
    uint64_t i = 0, un = (uint64_t)n;
    svbool_t pg = svwhilelt_b64(i, un);
    while (svptest_any(svptrue_b64(), pg)) {
        svst1_u64(pg, dst + i, svrevb_u64_x(pg, svld1_u64(pg, src + i)));
        i += svcntd();
        pg = svwhilelt_b64(i, un);
    }
}
#endif

/* ---- NEON Kogge-Stone prefix sum (delta decode without GPR-NEON cross-domain moves) ---- */
static inline void kp_prefix_sum_u32_scalar(uint32_t *dst, const uint32_t *src, int64_t n, uint32_t init) {
    uint32_t acc = init;
    for (int64_t i = 0; i < n; i++) {
        acc += src[i];
        dst[i] = acc;
    }
}

#if defined(__ARM_NEON)
static inline void kp_prefix_sum_u32_neon(uint32_t *dst, const uint32_t *src, int64_t n, uint32_t init) {
    int64_t i = 0;
    uint32x4_t vzero = vdupq_n_u32(0);
    uint32x4_t vcarry = vdupq_n_u32(init);
    for (; i + 4 <= n; i += 4) {
        uint32x4_t x = vld1q_u32(src + i);
        x = vaddq_u32(x, vextq_u32(vzero, x, 3));
        x = vaddq_u32(x, vextq_u32(vzero, x, 2));
        x = vaddq_u32(x, vcarry);
        vst1q_u32(dst + i, x);
        vcarry = vdupq_laneq_u32(x, 3);
    }
    uint32_t acc = vgetq_lane_u32(vcarry, 0);
    for (; i < n; i++) {
        acc += src[i];
        dst[i] = acc;
    }
}
#endif

/* ---- Packed 64-bit bitfield extraction (bitwidth <= 32, shift + mask across u64 slots) ---- */
static inline void kp_packed_fields_extract_u32_scalar(
    uint32_t *dst, const uint64_t *src, int64_t n, uint32_t shift, uint32_t mask
) {
    for (int64_t i = 0; i < n; i++) {
        dst[i] = (uint32_t)(src[i] >> (shift & 63u)) & mask;
    }
}

#if defined(__ARM_NEON)
static inline void kp_packed_fields_extract_u32_neon(
    uint32_t *dst, const uint64_t *src, int64_t n, uint32_t shift, uint32_t mask
) {
    int64_t i = 0;
    int32x2_t vsh = vdup_n_s32(-(int32_t)(shift & 63u));
    uint32x2_t vmsk = vdup_n_u32(mask);
    for (; i + 2 <= n; i += 2) {
        uint64x2_t v = vld1q_u64(src + i);
        uint64x2_t s = vshlq_u64(v, vmovl_s32(vsh));
        uint32x2_t u = vand_u32(vmovn_u64(s), vmsk);
        vst1_u32(dst + i, u);
    }
    for (; i < n; i++) {
        dst[i] = (uint32_t)(src[i] >> (shift & 63u)) & mask;
    }
}
#endif

/* Unpack 16 packed 4-bit nibbles from 8 source bytes into 16 byte elements (bitunpack/Varint/Hex). */
#if defined(__ARM_NEON)
static inline uint8x16_t kp_bitunpack_nibble_u8_neon(const uint8_t *src8) {
    uint8x8_t v = vld1_u8(src8);
    uint8x8_t lo = vand_u8(v, vdup_n_u8(0x0fu));
    uint8x8_t hi = vshr_n_u8(v, 4);
    uint8x8x2_t zipped = vzip_u8(lo, hi);
    return vcombine_u8(zipped.val[0], zipped.val[1]);
}
#endif


/* ---- Little-endian byte-stream stores (LZ block headers: length & offset fields) ---- */
static inline void kp_put_le16_scalar(uint8_t *p, uint16_t v) {
    p[0] = (uint8_t)v;
    p[1] = (uint8_t)(v >> 8);
}

static inline void kp_put_le24_scalar(uint8_t *p, uint32_t v) {
    p[0] = (uint8_t)v;
    p[1] = (uint8_t)(v >> 8);
    p[2] = (uint8_t)(v >> 16);
}

static inline void kp_put_le32_scalar(uint8_t *p, uint32_t v) {
    p[0] = (uint8_t)v;
    p[1] = (uint8_t)(v >> 8);
    p[2] = (uint8_t)(v >> 16);
    p[3] = (uint8_t)(v >> 24);
}

/* A literal header encodes length - 1 in at most 32 bits. The low tag
 * bits are 00. Check room for both header and body before any store.
 * Return the header size (1..5), or zero without writing on failure. */
static inline int64_t kp_lz_literal_header(uint8_t *dst, int64_t dst_len, int64_t lit_len) {
    if (lit_len <= 0 || lit_len > (int64_t)UINT32_MAX + 1 || dst_len <= lit_len) {
        return 0;
    }
    const uint32_t n = (uint32_t)(lit_len - 1);
    if (n < 60u) {
        dst[0] = (uint8_t)(n << 2);
        return 1;
    }
    /* dst_len > lit_len > 0, so the subtraction cannot overflow. */
    const int64_t room = dst_len - lit_len;
    if (n < 256u) {
        if (room < 2) return 0;
        dst[0] = 0xF0u;
        dst[1] = (uint8_t)n;
        return 2;
    }
    if (n < 65536u) {
        if (room < 3) return 0;
        dst[0] = 0xF4u;
        kp_put_le16_scalar(dst + 1, (uint16_t)n);
        return 3;
    }
    if (n < 0x1000000u) {
        if (room < 4) return 0;
        dst[0] = 0xF8u;
        kp_put_le24_scalar(dst + 1, n);
        return 4;
    }
    if (room < 5) return 0;
    dst[0] = 0xFCu;
    kp_put_le32_scalar(dst + 1, n);
    return 5;
}

/* ---- Register group interleave (integer lane zip inside 128-bit groups, pure register moves) ---- */
#if defined(__ARM_NEON)
static inline uint64x2_t kp_zip1_u64x2_neon(uint64x2_t lhs, uint64x2_t rhs) {
    return vzip1q_u64(lhs, rhs);
}

static inline uint64x2_t kp_zip2_u64x2_neon(uint64x2_t lhs, uint64x2_t rhs) {
    return vzip2q_u64(lhs, rhs);
}

static inline uint64x2x2_t kp_zip1_u64x4_neon(uint64x2x2_t lhs, uint64x2x2_t rhs) {
    uint64x2x2_t result;
    result.val[0] = vzip1q_u64(lhs.val[0], rhs.val[0]);
    result.val[1] = vzip1q_u64(lhs.val[1], rhs.val[1]);
    return result;
}

static inline uint64x2x2_t kp_zip2_u64x4_neon(uint64x2x2_t lhs, uint64x2x2_t rhs) {
    uint64x2x2_t result;
    result.val[0] = vzip2q_u64(lhs.val[0], rhs.val[0]);
    result.val[1] = vzip2q_u64(lhs.val[1], rhs.val[1]);
    return result;
}

static inline uint8x16_t kp_zip1_u8x16_neon(uint8x16_t lhs, uint8x16_t rhs) {
    return vzip1q_u8(lhs, rhs);
}

static inline uint8x16_t kp_zip2_u8x16_neon(uint8x16_t lhs, uint8x16_t rhs) {
    return vzip2q_u8(lhs, rhs);
}
#endif

#endif /* KUNPENG_CODEC_OPS_H */
