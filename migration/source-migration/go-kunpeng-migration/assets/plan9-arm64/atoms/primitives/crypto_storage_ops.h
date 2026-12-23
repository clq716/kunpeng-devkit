/* Freestanding ARM64 crypto, GF(2^8) erasure coding, PMULL GHASH, 4-way ARX, RFC 1071 checksums
 * and big-integer limb arithmetic (64x64->128 wide multiply, multiply-accumulate with carry,
 * wide addition carry chain).
 * Constant-time execution on table/crypto paths; PROT_NONE guard-page safe.
 * SPDX-License-Identifier: MulanPSL-2.0
 */
#ifndef KUNPENG_CRYPTO_STORAGE_OPS_H
#define KUNPENG_CRYPTO_STORAGE_OPS_H

#include <stdint.h>
#if defined(__ARM_NEON)
#include <arm_neon.h>
#endif
#if defined(__ARM_FEATURE_SVE)
#include <arm_sve.h>
#endif

/* ---- GF(2^8) nibble-split dual TBL multiply-XOR: dst[i] ^= tbl_lo[src[i]&0xf] ^ tbl_hi[src[i]>>4] ---- */
static inline void kp_gf256_mul_xor_scalar(
    uint8_t *dst, const uint8_t *src, int64_t n,
    const uint8_t tbl_lo[16], const uint8_t tbl_hi[16]
) {
    for (int64_t i = 0; i < n; i++) {
        uint8_t b = src[i];
        dst[i] ^= tbl_lo[b & 0x0fu] ^ tbl_hi[b >> 4];
    }
}

#if defined(__ARM_NEON)
static inline void kp_gf256_mul_xor_neon(
    uint8_t *dst, const uint8_t *src, int64_t n,
    const uint8_t tbl_lo[16], const uint8_t tbl_hi[16]
) {
    uint8x16_t tlo = vld1q_u8(tbl_lo);
    uint8x16_t thi = vld1q_u8(tbl_hi);
    uint8x16_t mask0f = vdupq_n_u8(0x0fu);
    int64_t i = 0;
    for (; i + 64 <= n; i += 64) {
        uint8x16_t s0 = vld1q_u8(src + i);
        uint8x16_t s1 = vld1q_u8(src + i + 16);
        uint8x16_t s2 = vld1q_u8(src + i + 32);
        uint8x16_t s3 = vld1q_u8(src + i + 48);
        uint8x16_t d0 = vld1q_u8(dst + i);
        uint8x16_t d1 = vld1q_u8(dst + i + 16);
        uint8x16_t d2 = vld1q_u8(dst + i + 32);
        uint8x16_t d3 = vld1q_u8(dst + i + 48);
        d0 = veorq_u8(d0, veorq_u8(vqtbl1q_u8(tlo, vandq_u8(s0, mask0f)), vqtbl1q_u8(thi, vshrq_n_u8(s0, 4))));
        d1 = veorq_u8(d1, veorq_u8(vqtbl1q_u8(tlo, vandq_u8(s1, mask0f)), vqtbl1q_u8(thi, vshrq_n_u8(s1, 4))));
        d2 = veorq_u8(d2, veorq_u8(vqtbl1q_u8(tlo, vandq_u8(s2, mask0f)), vqtbl1q_u8(thi, vshrq_n_u8(s2, 4))));
        d3 = veorq_u8(d3, veorq_u8(vqtbl1q_u8(tlo, vandq_u8(s3, mask0f)), vqtbl1q_u8(thi, vshrq_n_u8(s3, 4))));
        vst1q_u8(dst + i, d0);
        vst1q_u8(dst + i + 16, d1);
        vst1q_u8(dst + i + 32, d2);
        vst1q_u8(dst + i + 48, d3);
    }
    for (; i + 16 <= n; i += 16) {
        uint8x16_t s = vld1q_u8(src + i);
        uint8x16_t d = vld1q_u8(dst + i);
        d = veorq_u8(d, veorq_u8(vqtbl1q_u8(tlo, vandq_u8(s, mask0f)), vqtbl1q_u8(thi, vshrq_n_u8(s, 4))));
        vst1q_u8(dst + i, d);
    }
    for (; i < n; i++) {
        uint8_t b = src[i];
        dst[i] ^= tbl_lo[b & 0x0fu] ^ tbl_hi[b >> 4];
    }
}
#endif

#if defined(__ARM_FEATURE_SVE)
static inline void kp_gf256_mul_xor_sve(
    uint8_t *dst, const uint8_t *src, int64_t n,
    const uint8_t tbl_lo[16], const uint8_t tbl_hi[16]
) {
    if (n <= 0) return;
    /* Guard-page-safe predicated load of exact 16-byte tables. */
    svbool_t pg16 = svwhilelt_b8((uint64_t)0, (uint64_t)16);
    svuint8_t tlo = svld1_u8(pg16, tbl_lo);
    svuint8_t thi = svld1_u8(pg16, tbl_hi);
    uint64_t i = 0, un = (uint64_t)n;
    svbool_t pg = svwhilelt_b8(i, un);
    while (svptest_any(svptrue_b8(), pg)) {
        svuint8_t vs = svld1_u8(pg, src + i);
        svuint8_t vd = svld1_u8(pg, dst + i);
        svuint8_t p_lo = svtbl_u8(tlo, svand_n_u8_x(pg, vs, 0x0fu));
        svuint8_t p_hi = svtbl_u8(thi, svlsr_n_u8_x(pg, vs, 4));
        svst1_u8(pg, dst + i, sveor_u8_x(pg, vd, sveor_u8_x(pg, p_lo, p_hi)));
        i += svcntb();
        pg = svwhilelt_b8(i, un);
    }
}
#endif

/* ---- PMULL 128-bit polynomial multiply & NIST SP 800-38D GHASH folding ---- */
#if defined(__ARM_NEON) && defined(__ARM_FEATURE_CRYPTO)
typedef struct {
    uint64x2_t lo;
    uint64x2_t mid;
    uint64x2_t hi;
} kp_clmul256_t;

static inline kp_clmul256_t kp_clmul128_neon(uint64x2_t a, uint64x2_t b) {
    poly64x2_t pa = vreinterpretq_p64_u64(a);
    poly64x2_t pb = vreinterpretq_p64_u64(b);
    uint64x2_t ax = veorq_u64(a, vextq_u64(a, a, 1));
    uint64x2_t bx = veorq_u64(b, vextq_u64(b, b, 1));
    uint64x2_t lo = vreinterpretq_u64_p128(
        vmull_p64(vget_lane_p64(vget_low_p64(pa), 0), vget_lane_p64(vget_low_p64(pb), 0))
    );
    uint64x2_t hi = vreinterpretq_u64_p128(vmull_high_p64(pa, pb));
    uint64x2_t m0 = vreinterpretq_u64_p128(
        vmull_p64((poly64_t)vgetq_lane_u64(ax, 0), (poly64_t)vgetq_lane_u64(bx, 0))
    );
    kp_clmul256_t out;
    out.lo = lo;
    out.mid = veorq_u64(m0, veorq_u64(lo, hi));
    out.hi = hi;
    return out;
}

static inline uint64x2_t kp_ghash_reduce_std_neon(kp_clmul256_t p) {
    /* Pure NEON register 2-step reduction modulo x^128 + x^7 + x^2 + x + 1 (0x87). */
    uint64x2_t z = vdupq_n_u64(0);
    uint64x2_t lo = veorq_u64(p.lo, vextq_u64(z, p.mid, 1));
    uint64x2_t hi = veorq_u64(p.hi, vextq_u64(p.mid, z, 1));
    poly64x2_t vpoly = vreinterpretq_p64_u64(vdupq_n_u64(0x87ULL));
    uint64x2_t t3 = vreinterpretq_u64_p128(vmull_high_p64(vreinterpretq_p64_u64(hi), vpoly));
    lo = veorq_u64(lo, vextq_u64(z, t3, 1));
    hi = veorq_u64(hi, vextq_u64(t3, z, 1));
    uint64x2_t t2 = vreinterpretq_u64_p128(vmull_p64((poly64_t)vgetq_lane_u64(hi, 0), (poly64_t)0x87ULL));
    return veorq_u64(lo, t2);
}

static inline uint64x2_t kp_ghash_mul_std_neon(uint64x2_t a_std, uint64x2_t b_std) {
    return kp_ghash_reduce_std_neon(kp_clmul128_neon(a_std, b_std));
}

static inline void kp_ghash_update_pmull(uint8_t state[16], const uint8_t h_key[16], const uint8_t *blocks, int64_t nblocks) {
    uint64x2_t s_std = vreinterpretq_u64_u8(vrbitq_u8(vld1q_u8(state)));
    uint64x2_t h_std = vreinterpretq_u64_u8(vrbitq_u8(vld1q_u8(h_key)));
    for (int64_t i = 0; i < nblocks; i++) {
        uint64x2_t b_std = vreinterpretq_u64_u8(vrbitq_u8(vld1q_u8(blocks + i * 16)));
        s_std = kp_ghash_mul_std_neon(veorq_u64(s_std, b_std), h_std);
    }
    vst1q_u8(state, vrbitq_u8(vreinterpretq_u8_u64(s_std)));
}

static inline void kp_ghash_update_4x_pmull(uint8_t state[16], const uint8_t h_key[16], const uint8_t *blocks, int64_t nblocks) {
    uint64x2_t s_std = vreinterpretq_u64_u8(vrbitq_u8(vld1q_u8(state)));
    uint64x2_t h1 = vreinterpretq_u64_u8(vrbitq_u8(vld1q_u8(h_key)));
    uint64x2_t h2 = kp_ghash_mul_std_neon(h1, h1);
    uint64x2_t h3 = kp_ghash_mul_std_neon(h2, h1);
    uint64x2_t h4 = kp_ghash_mul_std_neon(h2, h2);
    int64_t i = 0;
    for (; i + 4 <= nblocks; i += 4) {
        uint64x2_t b0 = veorq_u64(s_std, vreinterpretq_u64_u8(vrbitq_u8(vld1q_u8(blocks + i * 16))));
        uint64x2_t b1 = vreinterpretq_u64_u8(vrbitq_u8(vld1q_u8(blocks + (i + 1) * 16)));
        uint64x2_t b2 = vreinterpretq_u64_u8(vrbitq_u8(vld1q_u8(blocks + (i + 2) * 16)));
        uint64x2_t b3 = vreinterpretq_u64_u8(vrbitq_u8(vld1q_u8(blocks + (i + 3) * 16)));
        kp_clmul256_t p0 = kp_clmul128_neon(b0, h4);
        kp_clmul256_t p1 = kp_clmul128_neon(b1, h3);
        kp_clmul256_t p2 = kp_clmul128_neon(b2, h2);
        kp_clmul256_t p3 = kp_clmul128_neon(b3, h1);
        kp_clmul256_t acc;
        acc.lo = veorq_u64(veorq_u64(p0.lo, p1.lo), veorq_u64(p2.lo, p3.lo));
        acc.mid = veorq_u64(veorq_u64(p0.mid, p1.mid), veorq_u64(p2.mid, p3.mid));
        acc.hi = veorq_u64(veorq_u64(p0.hi, p1.hi), veorq_u64(p2.hi, p3.hi));
        s_std = kp_ghash_reduce_std_neon(acc);
    }
    for (; i < nblocks; i++) {
        uint64x2_t b = vreinterpretq_u64_u8(vrbitq_u8(vld1q_u8(blocks + i * 16)));
        s_std = kp_ghash_mul_std_neon(veorq_u64(s_std, b), h1);
    }
    vst1q_u8(state, vrbitq_u8(vreinterpretq_u8_u64(s_std)));
}
#endif

/* Register-only operations on the low 128 bits, with wrapping arithmetic. */
#if defined(__ARM_NEON) && defined(__aarch64__)
static inline uint64x2_t kp_rotl64_32_neon(uint64x2_t x) {
    return vreinterpretq_u64_u32(vrev64q_u32(vreinterpretq_u32_u64(x)));
}

static inline uint64x2_t kp_rotl64_1_neon(uint64x2_t x) {
    return vorrq_u64(vshlq_n_u64(x, 1), vshrq_n_u64(x, 63));
}

static inline uint64x2_t kp_madd_even_u32_neon(uint64x2_t acc, uint32x4_t a, uint32x4_t b) {
    /* PMULUDQ uses unsigned elements 0 and 2 of each source. */
    uint32x4_t even = vuzp1q_u32(a, b);
    return vmlal_u32(acc, vget_low_u32(even), vget_high_u32(even));
}

static inline uint8x16_t kp_xor3_u8x16_neon(uint8x16_t a, uint8x16_t b, uint8x16_t c) {
    return veorq_u8(veorq_u8(a, b), c);
}

static inline uint8x16x2_t kp_xor3_u8x32_neon(uint8x16x2_t a, uint8x16x2_t b, uint8x16x2_t c) {
    uint8x16x2_t out;
    out.val[0] = kp_xor3_u8x16_neon(a.val[0], b.val[0], c.val[0]);
    out.val[1] = kp_xor3_u8x16_neon(a.val[1], b.val[1], c.val[1]);
    return out;
}

static inline uint8x16_t kp_xor_shuffle_bytes_neon(uint8x16_t a, uint8x16_t b, uint8x16_t index) {
    /* PSHUFB ignores bits 4..6 and zeros the output byte when bit 7 is set. */
    return vqtbl1q_u8(veorq_u8(a, b), vandq_u8(index, vdupq_n_u8(0x8f)));
}
#endif

/* ---- 4-way vertical NEON ARX (ChaCha20 RFC 8439, zero cross-lane shuffle inside rounds) ---- */
#if defined(__ARM_NEON)
static inline uint32x4_t kp_rotl32_16_neon(uint32x4_t x) {
    return vreinterpretq_u32_u16(vrev32q_u16(vreinterpretq_u16_u32(x)));
}

static inline void kp_arx_qround4_neon(uint32x4_t *a, uint32x4_t *b, uint32x4_t *c, uint32x4_t *d) {
    *a = vaddq_u32(*a, *b); *d = kp_rotl32_16_neon(veorq_u32(*d, *a));
    *c = vaddq_u32(*c, *d); { uint32x4_t t = veorq_u32(*b, *c); *b = vsliq_n_u32(vshrq_n_u32(t, 20), t, 12); }
    *a = vaddq_u32(*a, *b); { uint32x4_t t = veorq_u32(*d, *a); *d = vsliq_n_u32(vshrq_n_u32(t, 24), t, 8); }
    *c = vaddq_u32(*c, *d); { uint32x4_t t = veorq_u32(*b, *c); *b = vsliq_n_u32(vshrq_n_u32(t, 25), t, 7); }
}

static inline void kp_transpose4x4_store_u32(
    uint8_t *out, int64_t word_off, uint32x4_t r0, uint32x4_t r1, uint32x4_t r2, uint32x4_t r3
) {
    uint32x4_t t0 = vtrn1q_u32(r0, r1);
    uint32x4_t t1 = vtrn2q_u32(r0, r1);
    uint32x4_t t2 = vtrn1q_u32(r2, r3);
    uint32x4_t t3 = vtrn2q_u32(r2, r3);
    uint32x4_t o0 = vreinterpretq_u32_u64(vtrn1q_u64(vreinterpretq_u64_u32(t0), vreinterpretq_u64_u32(t2)));
    uint32x4_t o1 = vreinterpretq_u32_u64(vtrn1q_u64(vreinterpretq_u64_u32(t1), vreinterpretq_u64_u32(t3)));
    uint32x4_t o2 = vreinterpretq_u32_u64(vtrn2q_u64(vreinterpretq_u64_u32(t0), vreinterpretq_u64_u32(t2)));
    uint32x4_t o3 = vreinterpretq_u32_u64(vtrn2q_u64(vreinterpretq_u64_u32(t1), vreinterpretq_u64_u32(t3)));
    vst1q_u8(out + word_off * 4, vreinterpretq_u8_u32(o0));
    vst1q_u8(out + 64 + word_off * 4, vreinterpretq_u8_u32(o1));
    vst1q_u8(out + 128 + word_off * 4, vreinterpretq_u8_u32(o2));
    vst1q_u8(out + 192 + word_off * 4, vreinterpretq_u8_u32(o3));
}

static inline void kp_chacha20_blocks4_neon(
    uint8_t out[256], const uint32_t key[8], const uint32_t nonce[3], uint32_t counter
) {
    uint32x4_t s0 = vdupq_n_u32(0x61707865u), s1 = vdupq_n_u32(0x3320646eu);
    uint32x4_t s2 = vdupq_n_u32(0x79622d32u), s3 = vdupq_n_u32(0x6b206574u);
    uint32x4_t s4 = vdupq_n_u32(key[0]), s5 = vdupq_n_u32(key[1]);
    uint32x4_t s6 = vdupq_n_u32(key[2]), s7 = vdupq_n_u32(key[3]);
    uint32x4_t s8 = vdupq_n_u32(key[4]), s9 = vdupq_n_u32(key[5]);
    uint32x4_t s10 = vdupq_n_u32(key[6]), s11 = vdupq_n_u32(key[7]);
    static const uint32_t ctr_off[4] = {0u, 1u, 2u, 3u};
    uint32x4_t s12 = vaddq_u32(vdupq_n_u32(counter), vld1q_u32(ctr_off));
    uint32x4_t s13 = vdupq_n_u32(nonce[0]), s14 = vdupq_n_u32(nonce[1]), s15 = vdupq_n_u32(nonce[2]);

    uint32x4_t x0 = s0, x1 = s1, x2 = s2, x3 = s3;
    uint32x4_t x4 = s4, x5 = s5, x6 = s6, x7 = s7;
    uint32x4_t x8 = s8, x9 = s9, x10 = s10, x11 = s11;
    uint32x4_t x12 = s12, x13 = s13, x14 = s14, x15 = s15;

    for (int r = 0; r < 10; r++) {
        kp_arx_qround4_neon(&x0, &x4, &x8, &x12);
        kp_arx_qround4_neon(&x1, &x5, &x9, &x13);
        kp_arx_qround4_neon(&x2, &x6, &x10, &x14);
        kp_arx_qround4_neon(&x3, &x7, &x11, &x15);
        kp_arx_qround4_neon(&x0, &x5, &x10, &x15);
        kp_arx_qround4_neon(&x1, &x6, &x11, &x12);
        kp_arx_qround4_neon(&x2, &x7, &x8, &x13);
        kp_arx_qround4_neon(&x3, &x4, &x9, &x14);
    }

    kp_transpose4x4_store_u32(out, 0,  vaddq_u32(x0, s0),  vaddq_u32(x1, s1),  vaddq_u32(x2, s2),  vaddq_u32(x3, s3));
    kp_transpose4x4_store_u32(out, 4,  vaddq_u32(x4, s4),  vaddq_u32(x5, s5),  vaddq_u32(x6, s6),  vaddq_u32(x7, s7));
    kp_transpose4x4_store_u32(out, 8,  vaddq_u32(x8, s8),  vaddq_u32(x9, s9),  vaddq_u32(x10, s10), vaddq_u32(x11, s11));
    kp_transpose4x4_store_u32(out, 12, vaddq_u32(x12, s12), vaddq_u32(x13, s13), vaddq_u32(x14, s14), vaddq_u32(x15, s15));
}
#endif

/* ---- RFC 1071 16-bit Internet ones-complement checksum (returns network-order 16-bit sum) ---- */
static inline uint16_t kp_internet_sum_fold16(uint64_t acc) {
    acc = (acc & 0xffffffffULL) + (acc >> 32);
    acc = (acc & 0xffffffffULL) + (acc >> 32);
    uint32_t s = (uint32_t)((acc & 0xffffULL) + (acc >> 16));
    s = (s & 0xffffu) + (s >> 16);
    return __builtin_bswap16((uint16_t)s);
}

/* Adds a starting value to a folded sum and flips the bits given in xorout (0xffff gives the header checksum). */
static inline uint16_t kp_internet_sum_finish(uint16_t sum, uint16_t initial, uint16_t xorout) {
    uint32_t total = (uint32_t)sum + initial;
    return (uint16_t)(((total & 0xffffu) + (total >> 16)) ^ xorout);
}

static inline uint16_t kp_internet_sum_scalar(const uint8_t *p, int64_t n) {
    uint64_t acc = 0;
    int64_t i = 0;
    for (; i + 8 <= n; i += 8) {
        uint64_t w;
        __builtin_memcpy(&w, p + i, 8);
        uint64_t sum = acc + w;
        acc = sum + (sum < acc ? 1ULL : 0ULL);
    }
    for (; i + 2 <= n; i += 2) {
        uint16_t hw;
        __builtin_memcpy(&hw, p + i, 2);
        uint64_t sum = acc + (uint64_t)hw;
        acc = sum + (sum < acc ? 1ULL : 0ULL);
    }
    if (i < n) {
        uint64_t sum = acc + (uint64_t)p[i];
        acc = sum + (sum < acc ? 1ULL : 0ULL);
    }
    return kp_internet_sum_fold16(acc);
}

#if defined(__ARM_NEON)
static inline uint16_t kp_internet_sum_neon(const uint8_t *p, int64_t n) {
    uint64_t acc = 0;
    int64_t i = 0;
    while (i + 16 <= n) {
        int64_t chunk_end = i + 16384;
        if (chunk_end > n) chunk_end = n;
        uint32x4_t a0 = vdupq_n_u32(0), a1 = vdupq_n_u32(0);
        uint32x4_t a2 = vdupq_n_u32(0), a3 = vdupq_n_u32(0);
        for (; i + 64 <= chunk_end; i += 64) {
            a0 = vpadalq_u16(a0, vreinterpretq_u16_u8(vld1q_u8(p + i)));
            a1 = vpadalq_u16(a1, vreinterpretq_u16_u8(vld1q_u8(p + i + 16)));
            a2 = vpadalq_u16(a2, vreinterpretq_u16_u8(vld1q_u8(p + i + 32)));
            a3 = vpadalq_u16(a3, vreinterpretq_u16_u8(vld1q_u8(p + i + 48)));
        }
        for (; i + 16 <= chunk_end; i += 16) {
            a0 = vpadalq_u16(a0, vreinterpretq_u16_u8(vld1q_u8(p + i)));
        }
        acc += (uint64_t)vaddlvq_u32(a0) + (uint64_t)vaddlvq_u32(a1)
             + (uint64_t)vaddlvq_u32(a2) + (uint64_t)vaddlvq_u32(a3);
    }
    for (; i + 2 <= n; i += 2) {
        uint16_t hw;
        __builtin_memcpy(&hw, p + i, 2);
        acc += (uint64_t)hw;
    }
    if (i < n) {
        acc += (uint64_t)p[i];
    }
    return kp_internet_sum_fold16(acc);
}
#endif

#if defined(__ARM_FEATURE_SVE)
static inline uint16_t kp_internet_sum_sve(const uint8_t *p, int64_t n) {
    if (n <= 0) return 0u;
    uint64_t i = 0, pairs = (uint64_t)(n >> 1), total = 0;
    while (i < pairs) {
        uint64_t chunk_end = i + 32768u;
        if (chunk_end > pairs) chunk_end = pairs;
        svuint32_t vacc = svdup_n_u32(0u);
        svbool_t pg32 = svwhilelt_b32(i, chunk_end);
        while (svptest_any(svptrue_b32(), pg32)) {
            svuint32_t v = svld1uh_u32(pg32, (const uint16_t *)(p + i * 2));
            vacc = svadd_u32_m(pg32, vacc, v);
            i += svcntw();
            pg32 = svwhilelt_b32(i, chunk_end);
        }
        total += (uint64_t)svaddv_u32(svptrue_b32(), vacc);
    }
    if (n & 1) {
        total += (uint64_t)p[n - 1];
    }
    return kp_internet_sum_fold16(total);
}
#endif

/* ---- Big-integer limb arithmetic: 64x64->128 wide multiply and in-place multiply-accumulate
 *      with a serial carry chain (z[i] += x[i]*y, returns the final carry). The exact-index
 *      alias case (z == x) is safe: each limb is read before it is written. ---- */
static inline void kp_u64_mul_wide(uint64_t a, uint64_t b, uint64_t *lo, uint64_t *hi) {
#if defined(__SIZEOF_INT128__)
    unsigned __int128 p = (unsigned __int128)a * (unsigned __int128)b;
    *lo = (uint64_t)p;
    *hi = (uint64_t)(p >> 64);
#else
    uint32_t a0 = (uint32_t)a, a1 = (uint32_t)(a >> 32);
    uint32_t b0 = (uint32_t)b, b1 = (uint32_t)(b >> 32);
    uint64_t p00 = (uint64_t)a0 * b0;
    uint64_t p01 = (uint64_t)a0 * b1;
    uint64_t p10 = (uint64_t)a1 * b0;
    uint64_t mid = (p00 >> 32) + (uint64_t)(uint32_t)p01 + (uint64_t)(uint32_t)p10;
    *lo = ((mid & 0xffffffffULL) << 32) | (p00 & 0xffffffffULL);
    *hi = (uint64_t)a1 * b1 + (p01 >> 32) + (p10 >> 32) + (mid >> 32);
#endif
}

/* A single return value keeps both halves available to the calling expression. */
typedef struct {
    uint64_t lo;
    uint64_t hi;
} kp_u64_pair_t;

static inline kp_u64_pair_t kp_u64_product(uint64_t a, uint64_t b) {
    kp_u64_pair_t p;
    kp_u64_mul_wide(a, b, &p.lo, &p.hi);
    return p;
}

/* Unsigned low/high words. flag_out is the x86 carry for add, borrow for sub. */
typedef struct {
    uint64_t lo_result;
    uint64_t hi_result;
    uint64_t flag_out;
} kp_u64_words_t;

static inline kp_u64_words_t kp_u64_add_pair(uint64_t lo_lhs, uint64_t lo_rhs,
                                              uint64_t hi_lhs, uint64_t hi_rhs) {
    uint64_t lo = lo_lhs + lo_rhs;
    uint64_t sum = hi_lhs + hi_rhs;
    uint64_t hi = sum + (lo < lo_lhs);
    return (kp_u64_words_t){lo, hi, (sum < hi_lhs) | (hi < sum)};
}

static inline kp_u64_words_t kp_u64_sub_pair(uint64_t lo_lhs, uint64_t lo_rhs,
                                              uint64_t hi_lhs, uint64_t hi_rhs) {
#if defined(__SIZEOF_INT128__)
    unsigned __int128 lhs = ((unsigned __int128)hi_lhs << 64) | lo_lhs;
    unsigned __int128 rhs = ((unsigned __int128)hi_rhs << 64) | lo_rhs;
    unsigned __int128 diff = lhs - rhs;
    return (kp_u64_words_t){(uint64_t)diff, (uint64_t)(diff >> 64), lhs < rhs};
#else
    uint64_t lo = lo_lhs - lo_rhs;
    uint64_t diff = hi_lhs - hi_rhs;
    uint64_t hi = diff - (lo_lhs < lo_rhs);
    return (kp_u64_words_t){lo, hi, (hi_lhs < hi_rhs) | (hi > diff)};
#endif
}

/* High word is only carry/borrow propagation (x86 ADCQ $0 / SBBQ $0), so the high
 * right operand is fixed at zero and takes no parameter. */
static inline kp_u64_words_t kp_u64_add_word(uint64_t lo_lhs, uint64_t lo_rhs, uint64_t hi_lhs) {
    return kp_u64_add_pair(lo_lhs, lo_rhs, hi_lhs, 0);
}

static inline kp_u64_words_t kp_u64_sub_word(uint64_t lo_lhs, uint64_t lo_rhs, uint64_t hi_lhs) {
    return kp_u64_sub_pair(lo_lhs, lo_rhs, hi_lhs, 0);
}

static inline uint64_t kp_bigint_addmul_carry_u64(uint64_t *z, const uint64_t *x, int64_t n, uint64_t y) {
    uint64_t carry = 0;
    for (int64_t i = 0; i < n; i++) {
        uint64_t lo, hi;
        kp_u64_mul_wide(x[i], y, &lo, &hi);
        uint64_t zi = z[i];
        uint64_t t = zi + lo;
        uint64_t c1 = t < zi;
        uint64_t t2 = t + carry;
        uint64_t c2 = t2 < t;
        carry = hi + c1 + c2;
        z[i] = t2;
    }
    return carry;
}

/* ---- Wide addition over n 64-bit limbs with a serial carry chain:
 *      z = x + y + carry, returns the carry out of the top limb. Branch-free
 *      and constant-time; the exact-index alias case (z == x or z == y) is
 *      safe because each limb is read before it is written. The two per-limb
 *      carry conditions are mutually exclusive, so the returned carry is
 *      always 0 or 1. Callers that add into double-width limb buffers simply
 *      discard the returned carry, which truncates the sum modulo 2^(64*n). ---- */
static inline uint64_t kp_bigint_add_carry_u64(
    uint64_t *z, const uint64_t *x, const uint64_t *y, int64_t n, uint64_t carry
) {
    for (int64_t i = 0; i < n; i++) {
        uint64_t xi = x[i], yi = y[i];
        uint64_t s = xi + yi;
        uint64_t c1 = s < xi;
        uint64_t s2 = s + carry;
        uint64_t c2 = s2 < s;
        carry = c1 + c2;
        z[i] = s2;
    }
    return carry;
}

/* ---- Prime-field modular arithmetic over n-limb little-endian arrays.
 *      Semi-reduced contract: 0 <= x,y < 2*p and 4*p <= 2^(64*n) (top-limb slack),
 *      so the primary add never carries out. Constant-time: no data-dependent
 *      branches or memory access. z may alias x or y exactly (limb read before
 *      write); the modulus array is read-only. ---- */
static inline uint64_t kp_fp_add_chain_u64(uint64_t *z, const uint64_t *x, const uint64_t *y, int64_t n) {
    uint64_t carry = 0;
    for (int64_t i = 0; i < n; i++) {
        uint64_t xi = x[i], yi = y[i];
        uint64_t t = xi + carry;
        uint64_t c1 = t < xi;
        uint64_t s = t + yi;
        uint64_t c2 = s < t;
        z[i] = s;
        carry = c1 | c2; /* c1=1 implies t wrapped to 0, so c2=0; carry stays in {0,1} */
    }
    return carry;
}
/* z = x - y with a serial borrow chain; returns the final borrow (0 or 1). */
static inline uint64_t kp_fp_sub_chain_u64(uint64_t *z, const uint64_t *x, const uint64_t *y, int64_t n) {
    uint64_t borrow = 0;
    for (int64_t i = 0; i < n; i++) {
        uint64_t xi = x[i], yi = y[i];
        uint64_t t = xi - borrow;
        uint64_t b1 = xi < borrow;
        uint64_t s = t - yi;
        uint64_t b2 = t < yi;
        z[i] = s;
        borrow = b1 | b2; /* b1=1 implies t saturated to all-ones, so b2=0 */
    }
    return borrow;
}
/* b in {0,1} -> {0x0, all-ones}; constant-time. */
static inline uint64_t kp_fp_borrow_mask_u64(uint64_t b) {
    return (uint64_t)0 - (b & 1u);
}
/* v == 0 -> 0x0, any other v -> all-ones; constant-time (normalizes arbitrary
 * nonzero selector values before masking). */
static inline uint64_t kp_fp_nonzero_mask_u64(uint64_t v) {
    uint64_t t = v | ((uint64_t)0 - v);
    return (uint64_t)0 - (t >> 63);
}
/* z[i] += m[i] & mask with a serial carry chain; returns the final carry. */
static inline uint64_t kp_fp_add_masked_chain_u64(uint64_t *z, const uint64_t *m, uint64_t mask, int64_t n) {
    uint64_t carry = 0;
    for (int64_t i = 0; i < n; i++) {
        uint64_t mi = m[i] & mask;
        uint64_t zi = z[i];
        uint64_t t = zi + carry;
        uint64_t c1 = t < zi;
        uint64_t s = t + mi;
        uint64_t c2 = s < t;
        z[i] = s;
        carry = c1 | c2;
    }
    return carry;
}
/* z = x + y with semi-reduced modular correction: primary add, subtract the
 * doubled modulus 2p, then add 2p back under an all-ones borrow mask.
 * Branch-free; result satisfies z == (x+y) mod 2p, hence z congruent to
 * x+y (mod p) with 0 <= z < 2*p under the contract above. */
static inline void kp_fp_modadd_2p_u64(uint64_t *z, const uint64_t *x, const uint64_t *y, const uint64_t *p2, int64_t n) {
    (void)kp_fp_add_chain_u64(z, x, y, n);              /* carry-out must be 0 under top-limb slack */
    uint64_t borrow = kp_fp_sub_chain_u64(z, z, p2, n); /* z -= 2p; borrow = (x+y < 2p) */
    uint64_t mask = kp_fp_borrow_mask_u64(borrow);
    (void)kp_fp_add_masked_chain_u64(z, p2, mask, n);   /* add 2p back only when borrowed */
}
/* Constant-time conditional overwrite: z = choice ? x : z, limb-wise. */
static inline void kp_fp_cmov_u64(uint64_t *z, const uint64_t *x, int64_t n, uint64_t choice) {
    uint64_t mask = kp_fp_nonzero_mask_u64(choice);
    for (int64_t i = 0; i < n; i++) {
        z[i] = (z[i] & ~mask) | (x[i] & mask);
    }
}

 /* KUNPENG_CRYPTO_STORAGE_OPS_H */
/* Constant-time conditional swap of two n-limb arrays via the XOR-mask trick:
 * t = (x[i] ^ y[i]) & mask; x[i] ^= t; y[i] ^= t. choice is normalized first
 * (any nonzero value selects the swap, 0 leaves both arrays unchanged), so the
 * semantics match kp_fp_cmov_u64 for arbitrary selector values. The same t is
 * applied to both arrays limb-wise; x and y may alias exactly (then the swap
 * is the identity). No data-dependent branches or memory access. */
static inline void kp_fp_cswap_mask_u64(uint64_t *x, uint64_t *y, int64_t n, uint64_t choice) {
    uint64_t mask = kp_fp_nonzero_mask_u64(choice);
    for (int64_t i = 0; i < n; i++) {
        uint64_t t = (x[i] ^ y[i]) & mask;
        x[i] ^= t;
        y[i] ^= t;
    }
}
static inline void kp_fp_mul_wide_u64(uint64_t *z, const uint64_t *x, const uint64_t *y, int64_t n) {
    for (int64_t i = 0; i < n; i++) {
        uint64_t carry = 0;
        for (int64_t j = 0; j < n; j++) {
            uint64_t lo, hi;
            kp_u64_mul_wide(x[i], y[j], &lo, &hi);
            uint64_t zi = z[i + j];
            uint64_t t = zi + lo;
            uint64_t c1 = t < zi;
            uint64_t t2 = t + carry;
            uint64_t c2 = t2 < t;
            z[i + j] = t2;
            carry = hi + c1 + c2;
        }
        z[i + n] = carry;
    }
}
static inline void kp_fp_reduce_chain_u64(uint64_t *z, const uint64_t *p, int64_t n) {
    uint64_t borrow = kp_fp_sub_chain_u64(z, z, p, n); /* z -= p; borrow = (z < p) */
    uint64_t mask = kp_fp_borrow_mask_u64(borrow);
    (void)kp_fp_add_masked_chain_u64(z, p, mask, n);   /* add p back only when borrowed */
}

/* z = x - y with semi-reduced modular correction: primary subtract, expand
 * the final borrow into an all-ones mask, then add the doubled modulus 2p
 * back under that mask. Branch-free; result satisfies z == (x-y) mod 2p,
 * hence z congruent to x-y (mod p) with 0 <= z < 2*p under the contract
 * above. */
static inline void kp_fp_modsub_2p_u64(uint64_t *z, const uint64_t *x, const uint64_t *y, const uint64_t *p2, int64_t n) {
    uint64_t borrow = kp_fp_sub_chain_u64(z, x, y, n); /* z = x - y; borrow = (x < y) */
    uint64_t mask = kp_fp_borrow_mask_u64(borrow);
    (void)kp_fp_add_masked_chain_u64(z, p2, mask, n);  /* add 2p back only when borrowed */
}


static inline void kp_fp_widesub_p_u64(uint64_t *z, const uint64_t *x, const uint64_t *y, const uint64_t *p, int64_t n) {
    uint64_t borrow = kp_fp_sub_chain_u64(z, x, y, 2 * n);
    uint64_t mask = kp_fp_borrow_mask_u64(borrow);
    (void)kp_fp_add_masked_chain_u64(z + n, p, mask, n); /* add p * 2^(64n) only when borrowed */
}


static inline void kp_fp_mont_reduce_u64(uint64_t *z, const uint64_t *x, const uint64_t *p, int64_t n, uint64_t p0inv) {
    uint64_t v = 0, u = 0, t = 0;
    for (int64_t k = 0; k < 2 * n; k++) {
        /* Fold row products m_i * p[k-i] of rows i < k with p index >= 1:
         * each 128-bit product contributes lo to this column and hi one
         * column up through u, so both halves ride the same carry chain. */
        int64_t i0 = k >= n ? k - n + 1 : 0;
        int64_t i1 = (k < n ? k : n) - 1;
        for (int64_t i = i0; i <= i1; i++) {
            uint64_t m = z[i] * p0inv; /* row multiplier, low word only */
            uint64_t lo, hi;
            kp_u64_mul_wide(m, p[k - i], &lo, &hi);
            uint64_t s = v + lo;
            uint64_t c1 = s < v;
            v = s;
            uint64_t s2 = u + hi;
            uint64_t c2 = s2 < u;
            uint64_t s3 = s2 + c1;
            uint64_t c3 = s3 < s2;
            u = s3;
            t += c2 + c3;
        }
        /* Fold one limb of the wide input (columns 0..2n-1 read x[0..2n)). */
        uint64_t xk = x[k];
        uint64_t sx = v + xk;
        uint64_t cx1 = sx < v;
        v = sx;
        uint64_t su = u + cx1;
        uint64_t cx2 = su < u;
        u = su;
        t += cx2;
        /* Emit one limb: columns 0..n-1 double as row-multiplier seeds,
         * columns n..2n-1 carry the reduced result. */
        if (k < n) {
            z[k] = v;
        } else {
            z[k - n] = v;
        }
        v = u;
        u = t;
        t = 0;
        if (k < n) {
            /* Row k: m = z[k] * p0inv makes the discarded limb k congruent to
             * zero mod 2^64; its carry and the product high half both belong
             * to column k+1 (v after the shift), their carries to column
             * k+2 (u). */
            uint64_t m = z[k] * p0inv;
            uint64_t lo0, hi0;
            kp_u64_mul_wide(m, p[0], &lo0, &hi0);
            uint64_t dropped = z[k] + lo0;        /* congruent to 0 mod 2^64 */
            uint64_t c0 = dropped < z[k];         /* (z[k] + lo0) >> 64 */
            uint64_t sv = v + c0;
            uint64_t cv = sv < v;
            v = sv;
            uint64_t s2 = v + hi0;
            uint64_t c2 = s2 < v;
            v = s2;
            uint64_t s3 = u + cv;
            uint64_t c3 = s3 < u;
            uint64_t s4 = s3 + c2;
            uint64_t c4 = s4 < s3;
            u = s4;
            t += c3 + c4;
        }
    }
}

static inline void kp_fp_copy_limb_u64(uint64_t *dst, const uint64_t *src, int64_t n) {
    for (int64_t i = 0; i < n; i++) {
        dst[i] = src[i];
    }
}


/* z = 2*x mod p: self-add with carry capture, subtract p once (the carry
 * rides into the borrow chain), then masked add-back of p only when the
 * doubled value stayed below p (carry == 0 and borrow == 1). */
static inline void kp_fp_moddouble_u64(uint64_t *z, const uint64_t *x, const uint64_t *p, int64_t n) {
    uint64_t carry = kp_fp_add_chain_u64(z, x, x, n);
    uint64_t borrow = kp_fp_sub_chain_u64(z, z, p, n);
    uint64_t mask = kp_fp_borrow_mask_u64(borrow & (carry ^ 1u));
    (void)kp_fp_add_masked_chain_u64(z, p, mask, n);
}


/* z = -x mod p computed as a subtraction from an implicit zero minuend
 * (never as p - x, which maps x == 0 to p): limb-wise 0 - x with a borrow
 * chain, then masked add-back of p only when x was nonzero, so x == 0
 * stays 0 and 0 < x < p maps to p - x. */
static inline void kp_fp_neg_mod_u64(uint64_t *z, const uint64_t *x, const uint64_t *p, int64_t n) {
    uint64_t borrow = 0;
    for (int64_t i = 0; i < n; i++) {
        uint64_t xi = x[i];
        uint64_t t = (uint64_t)0 - borrow; /* 0 or all-ones */
        uint64_t b1 = t != 0;              /* borrow-in steals from limb */
        uint64_t s = t - xi;
        uint64_t b2 = t < xi;
        z[i] = s;
        borrow = b1 | b2; /* b1=1 implies t is all-ones, so b2=0 */
    }
    uint64_t mask = kp_fp_borrow_mask_u64(borrow);
    (void)kp_fp_add_masked_chain_u64(z, p, mask, n);
}



/* ---- In-place int16 Barrett reduction, constants parameterized (q, m, k),
 * faithful to the source asm truncating high-multiply idiom (no rounding
 * compensation): t = floor(v * m / 2^(16+k)) via signed high-multiply and
 * arithmetic shift, p[i] = v - t*q; v >= 0 lands in [0, q) whenever the
 * (q, m, k) triple satisfies floor(v*m / 2^(16+k)) = floor(v/q) on the
 * caller's value range (canonical lattice triple q=3329, m=20159, k=10);
 * a negative multiple of q maps to q, mirroring the mother asm. Invalid
 * parameters leave p untouched. ---- */
static inline void kp_barrett_reduce_i16_scalar(int16_t *p, int64_t plen, int32_t q, int32_t m, int32_t k) {
    if (q <= 0 || q > 32767 || m < -32768 || m > 32767 || k < 0 || k > 15) {
        return;
    }
    const int32_t shift = 16 + k;
    for (int64_t i = 0; i < plen; i++) {
        int32_t v = p[i];
        int32_t t = (v * m) >> shift;
        p[i] = (int16_t)(v - t * q);
    }
}

#if defined(__ARM_NEON)
static inline void kp_barrett_reduce_i16_neon(int16_t *p, int64_t plen, int32_t q, int32_t m, int32_t k) {
    if (q <= 0 || q > 32767 || m < -32768 || m > 32767 || k < 0 || k > 15) {
        return;
    }
    const int32_t shift = 16 + k;
    /* k is a runtime parameter: SSHL with a negative lane count performs the
     * same per-lane arithmetic right shift as SSHR with a constant immediate. */
    const int32x4_t negshift = vdupq_n_s32(-shift);
    const int16x8_t qv = vdupq_n_s16((int16_t)q);
    const int16x8_t mv = vdupq_n_s16((int16_t)m);
    int64_t i = 0;
    for (; i + 8 <= plen; i += 8) {
        int16x8_t v = vld1q_s16(p + i);
        int32x4_t lo = vmull_s16(vget_low_s16(v), vget_low_s16(mv));
        int32x4_t hi = vmull_high_s16(v, mv);
        lo = vshlq_s32(lo, negshift);
        hi = vshlq_s32(hi, negshift);
        int16x8_t t = vcombine_s16(vqmovn_s32(lo), vqmovn_s32(hi));
        vst1q_s16(p + i, vmlsq_s16(v, t, qv));
    }
    for (; i < plen; i++) {
        int32_t v = p[i];
        int32_t t = (v * m) >> shift;
        p[i] = (int16_t)(v - t * q);
    }
}
#endif

#endif
