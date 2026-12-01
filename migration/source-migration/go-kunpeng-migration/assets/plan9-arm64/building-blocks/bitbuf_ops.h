/* Freestanding ARM64 bit-buffer micro-kernels for c2plan9 / Playbook synthesis.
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

/* LSB-first bit-buffer flush: commits 8 bytes whenever nbits >= 64 (strictly over-full variant). */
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

/* Branchless MSB bit extraction (valid for 0 <= n <= 32, bits_consumed < 64). */
static inline uint32_t kp_bitbuf_extract_msb(uint64_t value, uint32_t bits_consumed, uint32_t n) {
    uint64_t shifted = value << (bits_consumed & 63u);
    uint64_t mask = (n >= 64u) ? ~0ULL : ((1ULL << n) - 1ULL);
    return (uint32_t)((shifted >> ((64u - n) & 63u)) & mask);
}

#endif /* KUNPENG_BITBUF_OPS_H */
