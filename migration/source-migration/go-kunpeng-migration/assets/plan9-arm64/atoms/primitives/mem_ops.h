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

#endif /* KUNPENG_MEM_OPS_H */
