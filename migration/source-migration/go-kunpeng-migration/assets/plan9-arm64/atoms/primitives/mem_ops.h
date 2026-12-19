/* Freestanding ARM64 inline memory copy, fill, zero & compare blocks.
 * Zero libc symbols (`BL memcpy`/`BL memset` prevented via loop barrier);
 * zero over-read/over-write past length n (PROT_NONE guard-page safe).
 * SPDX-License-Identifier: MulanPSL-2.0
 */
#ifndef KUNPENG_MEM_OPS_H
#define KUNPENG_MEM_OPS_H

#include <stdint.h>

static inline void kp_memcpy_inline(void *dst, const void *src, int64_t n) {
    if (n <= 0 || dst == src) {
        return;
    }
    uint8_t *d = (uint8_t *)dst;
    const uint8_t *s = (const uint8_t *)src;
    while (n >= 8) {
        uint64_t v;
        __builtin_memcpy(&v, s, 8);
        __builtin_memcpy(d, &v, 8);
        s += 8;
        d += 8;
        n -= 8;
        __asm__ volatile("" : "+r"(d), "+r"(s) : : "memory");
    }
    while (n > 0) {
        *d++ = *s++;
        n--;
        __asm__ volatile("" : : : "memory");
    }
}

static inline void kp_memset_inline(void *dst, uint8_t val, int64_t n) {
    if (n <= 0) {
        return;
    }
    uint8_t *d = (uint8_t *)dst;
    uint64_t v64 = (uint64_t)val * 0x0101010101010101ULL;
    while (n >= 8) {
        __builtin_memcpy(d, &v64, 8);
        d += 8;
        n -= 8;
        __asm__ volatile("" : "+r"(d) : : "memory");
    }
    while (n > 0) {
        *d++ = val;
        n--;
        __asm__ volatile("" : : : "memory");
    }
}

static inline void kp_memzero_inline(void *dst, int64_t n) {
    kp_memset_inline(dst, 0, n);
}

static inline int64_t kp_memcmp_inline(const void *a, const void *b, int64_t n) {
    const uint8_t *pa = (const uint8_t *)a;
    const uint8_t *pb = (const uint8_t *)b;
    while (n >= 8) {
        uint64_t va, vb;
        __builtin_memcpy(&va, pa, 8);
        __builtin_memcpy(&vb, pb, 8);
        if (va != vb) {
            for (int i = 0; i < 8; i++) {
                if (pa[i] != pb[i]) {
                    return (int64_t)pa[i] - (int64_t)pb[i];
                }
            }
        }
        pa += 8;
        pb += 8;
        n -= 8;
    }
    for (int64_t i = 0; i < n; i++) {
        if (pa[i] != pb[i]) {
            return (int64_t)pa[i] - (int64_t)pb[i];
        }
    }
    return 0;
}

/* Atomic compare-and-swap on a naturally aligned 32-bit word.
 * Swap happens only while *addr still holds oldval; the previously stored
 * value is returned on both the success and the failure path, matching the
 * Go sync/atomic CompareAndSwapUint32 contract. Ordering is sequentially
 * consistent (__ATOMIC_SEQ_CST) on both paths, mirroring the x86
 * LOCK CMPXCHG baseline. addr must be 4-byte aligned: ARM64 exclusive
 * accesses fault on unaligned addresses where x86 tolerated them. Keep the
 * compiler-generated exclusive pair unmodified; do not add memory accesses
 * between its load and store halves.
 */
static inline uint32_t kp_cas_u32(uint32_t *addr, uint32_t oldval, uint32_t newval) {
    uint32_t prev = oldval;
    __atomic_compare_exchange_n(addr, &prev, newval, 0, __ATOMIC_SEQ_CST, __ATOMIC_SEQ_CST);
    return prev;
}

/* Atomic compare-and-swap on a naturally aligned 64-bit word.
 * Same contract as kp_cas_u32 with 8-byte natural alignment.
 */
static inline uint64_t kp_cas_u64(uint64_t *addr, uint64_t oldval, uint64_t newval) {
    uint64_t prev = oldval;
    __atomic_compare_exchange_n(addr, &prev, newval, 0, __ATOMIC_SEQ_CST, __ATOMIC_SEQ_CST);
    return prev;
}

/* Bitwise read-modify-write operations return the previous value.
 * Use natural alignment (1, 4 or 8 bytes) and sequential consistency.
 * Keep the generated atomic sequence intact, including any retries.
 * For fetch-and the compiler handles mask inversion when using LDCLR.
 */
static inline uint32_t kp_and_u32(uint32_t *addr, uint32_t mask) {
    return __atomic_fetch_and(addr, mask, __ATOMIC_SEQ_CST);
}

static inline uint64_t kp_and_u64(uint64_t *addr, uint64_t mask) {
    return __atomic_fetch_and(addr, mask, __ATOMIC_SEQ_CST);
}

static inline uint32_t kp_or_u32(uint32_t *addr, uint32_t val) {
    return __atomic_fetch_or(addr, val, __ATOMIC_SEQ_CST);
}

static inline uint64_t kp_or_u64(uint64_t *addr, uint64_t val) {
    return __atomic_fetch_or(addr, val, __ATOMIC_SEQ_CST);
}

static inline uint8_t kp_and_u8(uint8_t *addr, uint8_t mask) {
    return __atomic_fetch_and(addr, mask, __ATOMIC_SEQ_CST);
}

static inline uint8_t kp_or_u8(uint8_t *addr, uint8_t val) {
    return __atomic_fetch_or(addr, val, __ATOMIC_SEQ_CST);
}

static inline uint32_t kp_xor_u32(uint32_t *addr, uint32_t val) {
    return __atomic_fetch_xor(addr, val, __ATOMIC_SEQ_CST);
}

static inline uint64_t kp_xor_u64(uint64_t *addr, uint64_t val) {
    return __atomic_fetch_xor(addr, val, __ATOMIC_SEQ_CST);
}

/* Atomic exchange on a naturally aligned fixed-width unsigned integer.
 * Stores val and returns the previously stored value with sequentially
 * consistent ordering (__ATOMIC_SEQ_CST), matching the Go sync/atomic Swap
 * contract and the x86 XCHG baseline. addr must be naturally aligned for
 * the chosen width: ARM64 atomic accesses fault on unaligned addresses.
 * Intended for atomic swap semantics only; it must not replace plain
 * assignment, and it must not be applied to GC pointer words.
 */
static inline uint32_t kp_exchange_u32(uint32_t *addr, uint32_t val) {
    return __atomic_exchange_n(addr, val, __ATOMIC_SEQ_CST);
}

static inline uint64_t kp_exchange_u64(uint64_t *addr, uint64_t val) {
    return __atomic_exchange_n(addr, val, __ATOMIC_SEQ_CST);
}

static inline uint8_t kp_exchange_u8(uint8_t *addr, uint8_t val) {
    return __atomic_exchange_n(addr, val, __ATOMIC_SEQ_CST);
}

/* Atomic fetch-and-add on a naturally aligned fixed-width unsigned integer.
 * Adds delta and returns the previous value with sequentially consistent
 * ordering (__ATOMIC_SEQ_CST), matching the Go sync/atomic Add contract and
 * the x86 LOCK XADDL/LOCK XADDQ baseline. Addition wraps modulo 2^N, so a
 * negative increment is passed as its two's-complement bit pattern. addr
 * must be naturally aligned for the chosen width: ARM64 atomic accesses
 * fault on unaligned addresses. Keep the generated atomic sequence intact.
 * Intended for unsigned fixed-width arithmetic only; it must not be applied
 * to GC pointer words.
 */
static inline uint32_t kp_fetch_add_u32(uint32_t *addr, uint32_t delta) {
    return __atomic_fetch_add(addr, delta, __ATOMIC_SEQ_CST);
}

static inline uint64_t kp_fetch_add_u64(uint64_t *addr, uint64_t delta) {
    return __atomic_fetch_add(addr, delta, __ATOMIC_SEQ_CST);
}

#endif /* KUNPENG_MEM_OPS_H */
