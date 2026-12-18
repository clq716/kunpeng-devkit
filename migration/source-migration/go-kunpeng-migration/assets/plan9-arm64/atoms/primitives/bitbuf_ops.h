/* Freestanding ARM64 bit-buffer micro-kernels for c2plan9.py / Playbook synthesis.
 * SPDX-License-Identifier: MulanPSL-2.0
 */
#ifndef KUNPENG_BITBUF_OPS_H
#define KUNPENG_BITBUF_OPS_H

#include <stdint.h>

static inline uint64_t kp_load_le64(const uint8_t *p) {
    uint64_t v;
    __builtin_memcpy(&v, p, 8);
    return v;
}

static inline uint32_t kp_load_le32(const uint8_t *p) {
    uint32_t v;
    __builtin_memcpy(&v, p, 4);
    return v;
}

static inline void kp_store_le64(uint8_t *p, uint64_t v) {
    __builtin_memcpy(p, &v, 8);
}

/* LSB-first 64-bit bit-buffer refill from forward stream (requires caller >=8B readable slack).
 * Multi-stream decoders keep each stream's state in its own locals/registers and
 * call this per stream, interleaved with decode work; array-batching streams was
 * measured slower than per-stream calls on Kunpeng 920 (pointer-array indexing
 * defeats register residency), so no 4x batching helper is provided. */
static inline void kp_bitbuf_refill_lsb64(
    const uint8_t **src, uint64_t *bits, uint32_t *nbits
) {
    uint32_t need_bytes = (64u - *nbits) >> 3;
    if (need_bytes > 0) {
        uint64_t next = kp_load_le64(*src);
        *bits |= next << (*nbits);
        *src += need_bytes;
        *nbits += need_bytes << 3;
    }
}

/* LSB-first bit-buffer append (commit at >= 64 variant): commits one little-endian
 * 8-byte word whenever cur + len >= 64, so the exactly-64 case flushes immediately
 * and leaves a 0-bit residual. This is not the strictly-over-full contract; when the
 * reference model keeps a 64-bit state pending, use the *_overflow variant below.
 * Valid input: 0 <= *nbits <= 63, *bits must be zero above *nbits, 0 <= len <= 64,
 * and code must be masked to its low len bits. Each commit is one 8-byte
 * little-endian store, so *dst must have 8 writable bytes at that moment. After the
 * call 0 <= *nbits <= 63 with *bits zero above *nbits, and *dst advanced by 0 or 8. */
static inline void kp_bitbuf_append_lsb64(
    uint8_t **dst, uint64_t *bits, uint32_t *nbits, uint64_t code, uint32_t len
) {
    uint32_t cur = *nbits;
    if (cur + len >= 64u) {
        uint64_t full = (*bits) | (code << cur);
        kp_store_le64(*dst, full);
        *dst += 8;
        uint32_t spill = 64u - cur;
        *bits = (spill < 64u) ? (code >> spill) : 0;
        *nbits = cur + len - 64u;
    } else {
        *bits |= code << cur;
        *nbits = cur + len;
    }
}

/* Strictly-over-full LSB-first bit-buffer append: commits one little-endian 8-byte
 * word only when cur + len > 64; the exactly-64 case keeps all 64 bits pending until
 * a later append pushes past 64, and a zero-length append on a full state commits
 * nothing and changes nothing. 0 <= *nbits <= 64 holds after every call. Shift
 * counts never reach 64: a full pending state contributes no word bits and moves the
 * whole code into the residual via explicit branches, mirroring Go semantics where a
 * shift count >= 64 yields 0 instead of C undefined behavior. Valid input:
 * 0 <= *nbits <= 64, *bits must be zero above *nbits, 0 <= len <= 64, and code must
 * be masked to its low len bits. Each commit is one 8-byte little-endian store, so
 * *dst must have 8 writable bytes at that moment. After the call *bits is zero
 * above *nbits. */
static inline void kp_bitbuf_append_lsb64_overflow(
    uint8_t **dst, uint64_t *bits, uint32_t *nbits, uint64_t code, uint32_t len
) {
    uint32_t cur = *nbits;
    uint32_t total = cur + len;
    if (total > 64u) {
        uint64_t full = *bits;
        if (cur < 64u) {
            full |= code << cur;      /* cur in 1..63 here, residual shift below is 1..63 */
        }
        kp_store_le64(*dst, full);
        *dst += 8;
        if (cur < 64u) {
            *bits = code >> (64u - cur);
        } else {
            *bits = code;             /* residual shift width 0: whole code moves down */
        }
        *nbits = total - 64u;
    } else if (cur < 64u) {
        *bits |= code << cur;
        *nbits = total;
    }
    /* total == 64 with cur == 64 means len == 0: state unchanged, matching Go's
     * `code << 64` evaluating to 0. */
}

/* MSB-first tail-relative bitReader refill (single conditional, 32-bit stride). */
static inline void kp_bitbuf_refill_tail32(
    const uint8_t *base, uint64_t *off, uint64_t *value, uint8_t *bits_read
) {
    if (*bits_read >= 32 && *off >= 4) {
        *off -= 4;
        uint32_t low = kp_load_le32(base + *off);
        *value = (*value << 32) | (uint64_t)low;
        *bits_read -= 32;
    }
}

/* Branchless MSB-first 64-bit tail refill: consumes whole-byte slack in one unaligned load.
 * Use once per iteration instead of repeated 32-bit checks to cut branch pressure inside FSE loops.
 */
static inline void kp_bitbuf_refill_tail64(
    const uint8_t *base, uint64_t *off, uint64_t *value, uint32_t *bits_consumed
) {
    if (*off >= 8) {
        uint32_t skip = *bits_consumed >> 3;
        *off -= skip;
        *value = kp_load_le64(base + *off);
        *bits_consumed &= 7u;
        return;
    }
    if (*bits_consumed >= 32 && *off >= 4) {
        *off -= 4;
        *value = (*value << 32) | (uint64_t)kp_load_le32(base + *off);
        *bits_consumed -= 32u;
    }
}

/* Unchecked branchless MSB-first 64-bit tail refill when outer loop guarantees *off >= 8.
 * Eliminates the inner-loop branch check once the enclosing batch loop verifies *off >= 8.
 */
static inline void kp_bitbuf_refill_tail64_unchecked(
    const uint8_t *base, uint64_t *off, uint64_t *value, uint32_t *bits_consumed
) {
    uint32_t skip = *bits_consumed >> 3;
    *off -= skip;
    *value = kp_load_le64(base + *off);
    *bits_consumed &= 7u;
}

/* Pack 4 decoded bytes into one 32-bit GPR writeback (avoids byte-by-byte STRB overhead). */
static inline void kp_bitbuf_pack4_u8(
    uint8_t *dst, uint8_t b0, uint8_t b1, uint8_t b2, uint8_t b3
) {
    uint32_t w = (uint32_t)b0 | ((uint32_t)b1 << 8) | ((uint32_t)b2 << 16) | ((uint32_t)b3 << 24);
    __builtin_memcpy(dst, &w, 4);
}

/* Pack 8 decoded bytes into one 64-bit GPR writeback (avoids byte-by-byte STRB overhead). */
static inline void kp_bitbuf_pack8_u8(
    uint8_t *dst,
    uint8_t b0, uint8_t b1, uint8_t b2, uint8_t b3,
    uint8_t b4, uint8_t b5, uint8_t b6, uint8_t b7
) {
    uint64_t w = (uint64_t)b0
        | ((uint64_t)b1 << 8)
        | ((uint64_t)b2 << 16)
        | ((uint64_t)b3 << 24)
        | ((uint64_t)b4 << 32)
        | ((uint64_t)b5 << 40)
        | ((uint64_t)b6 << 48)
        | ((uint64_t)b7 << 56);
    kp_store_le64(dst, w);
}

/* Streaming read prefetch hint (maps to ARM64 PRFM PLDL1STRM). */
static inline void kp_prefetch_read(const void *p) {
    __builtin_prefetch(p, 0, 0);
}

/* Branchless MSB bit extraction (valid for 0 <= n <= 32, bits_consumed < 64). */
static inline uint32_t kp_bitbuf_extract_msb(uint64_t value, uint32_t bits_consumed, uint32_t n) {
    uint64_t shifted = value << (bits_consumed & 63u);
    uint64_t mask = (n >= 64u) ? ~0ULL : ((1ULL << n) - 1ULL);
    return (uint32_t)((shifted >> ((64u - n) & 63u)) & mask);
}

/* Batch-concatenate up to 4 LSB-first variable-bit codes into a 64-bit accumulator and flush full bytes. */
static inline void kp_code_concat_batch4_u64(
    uint8_t **dst, uint64_t *bitbuf, uint32_t *bitcnt,
    uint64_t c0, uint32_t n0, uint64_t c1, uint32_t n1,
    uint64_t c2, uint32_t n2, uint64_t c3, uint32_t n3
) {
    uint64_t b = *bitbuf;
    uint32_t cnt = *bitcnt;
    b |= (c0 << (cnt & 63u)); cnt += n0;
    b |= (c1 << (cnt & 63u)); cnt += n1;
    if (cnt >= 32u) {
        uint32_t lo = (uint32_t)b;
        __builtin_memcpy(*dst, &lo, 4);
        *dst += 4;
        b >>= 32;
        cnt -= 32u;
    }
    b |= (c2 << (cnt & 63u)); cnt += n2;
    b |= (c3 << (cnt & 63u)); cnt += n3;
    if (cnt >= 32u) {
        uint32_t lo = (uint32_t)b;
        __builtin_memcpy(*dst, &lo, 4);
        *dst += 4;
        b >>= 32;
        cnt -= 32u;
    }
    *bitbuf = b;
    *bitcnt = cnt;
}

#if defined(__ARM_FEATURE_SVE)
#include <arm_sve.h>

static inline void kp_gather_u32_sve(
    uint32_t *dst, const uint32_t *tbl, const uint32_t *idx, int64_t n
) {
    if (n <= 0) return;
    uint64_t i = 0, un = (uint64_t)n;
    svbool_t pg = svwhilelt_b32(i, un);
    while (svptest_any(svptrue_b32(), pg)) {
        svuint32_t vi = svld1_u32(pg, idx + i);
        svst1_u32(pg, dst + i, svld1_gather_u32index_u32(pg, tbl, vi));
        i += svcntw();
        pg = svwhilelt_b32(i, un);
    }
}

static inline void kp_scatter_u64_sve(
    uint64_t *tbl, const uint64_t *idx, const uint64_t *vals, int64_t n
) {
    if (n <= 0) return;
    uint64_t i = 0, un = (uint64_t)n;
    svbool_t pg = svwhilelt_b64(i, un);
    while (svptest_any(svptrue_b64(), pg)) {
        svuint64_t vi = svld1_u64(pg, idx + i);
        svuint64_t vv = svld1_u64(pg, vals + i);
        svst1_scatter_u64index_u64(pg, tbl, vi, vv);
        i += svcntd();
        pg = svwhilelt_b64(i, un);
    }
}
#endif

#endif /* KUNPENG_BITBUF_OPS_H */
