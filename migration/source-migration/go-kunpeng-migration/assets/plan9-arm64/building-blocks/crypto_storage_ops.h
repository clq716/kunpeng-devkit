/* Freestanding ARM64 crypto, GF(2^8) erasure coding, PMULL GHASH, 4-way ARX & RFC 1071 checksums.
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

#endif /* KUNPENG_CRYPTO_STORAGE_OPS_H */