/* SPDX-License-Identifier: MulanPSL-2.0 */
#ifndef KP_WORD_SHIFT_H
#define KP_WORD_SHIFT_H

#include <stdint.h>

static inline uint64_t kp_word_shift_pair(uint64_t a, uint64_t b, unsigned count,
                                          unsigned reverse, int left) {
    return left ? (a << count) | (b >> reverse)
                : (a >> count) | (b << reverse);
}

/* For disjoint slices and exact in-place shifts, the opposite traversal
 * carries bits from the preceding word. Both pointers then address the
 * same logical pair, without the extra word of lookahead. */
#define KP_FWD_LOAD                                                        \
    "ldp %[c], %[d], [%[x], #16]\n\t"                                      \
    "ldp %[a], %[b], [%[x]], #32\n\t"
#define KP_FWD_STORE                                                       \
    "stp %[c], %[d], [%[z], #16]\n\t"                                      \
    "stp %[a], %[b], [%[z]], #32\n\t"
#define KP_REV_LOAD                                                        \
    "ldp %[b], %[a], [%[x], #-16]\n\t"                                     \
    "ldp %[d], %[c], [%[x], #-32]!\n\t"
#define KP_REV_STORE                                                       \
    "stp %[b], %[a], [%[z], #-16]\n\t"                                     \
    "stp %[d], %[c], [%[z], #-32]!\n\t"

#define KP_SHIFT_FOUR(LOAD, MAIN, SIDE, STORE)                              \
    LOAD                                                                    \
    SIDE " %[p], %[a], %[rev]\n\t"                                         \
    MAIN " %[a], %[a], %[cnt]\n\t"                                         \
    SIDE " %[q], %[b], %[rev]\n\t"                                         \
    MAIN " %[b], %[b], %[cnt]\n\t"                                         \
    "orr %[a], %[a], %[spill]\n\t"                                         \
    "orr %[b], %[b], %[p]\n\t"                                             \
    SIDE " %[p], %[c], %[rev]\n\t"                                         \
    MAIN " %[c], %[c], %[cnt]\n\t"                                         \
    SIDE " %[spill], %[d], %[rev]\n\t"                                     \
    MAIN " %[d], %[d], %[cnt]\n\t"                                         \
    "orr %[c], %[c], %[q]\n\t"                                             \
    "orr %[d], %[d], %[p]\n\t"                                             \
    STORE

#define KP_SHIFT_EIGHT(LOAD, MAIN, SIDE, STORE)                             \
    __asm__ volatile(                                                       \
        "1:\n\t"                                                            \
        KP_SHIFT_FOUR(LOAD, MAIN, SIDE, STORE)                              \
        KP_SHIFT_FOUR(LOAD, MAIN, SIDE, STORE)                              \
        "subs %[blocks], %[blocks], #1\n\t"                                 \
        "b.ne 1b"                                                          \
        : [x] "+&r"(x), [z] "+&r"(z), [blocks] "+&r"(blocks),               \
          [spill] "+&r"(spill), [a] "=&r"(a), [b] "=&r"(b),                 \
          [c] "=&r"(c), [d] "=&r"(d), [p] "=&r"(p), [q] "=&r"(q)            \
        : [cnt] "r"(count), [rev] "r"(reverse) : "cc", "memory")

static inline uint64_t kp_shift_spill(uint64_t *z, int64_t n, const uint64_t *x,
                                       uint64_t count, int left) {
    uint64_t a, b, c, d, p, q, spill = 0;
    const uint64_t reverse = 64 - count;
    int64_t blocks = n / 8;
    if (left) {
        if (blocks) KP_SHIFT_EIGHT(KP_FWD_LOAD, "lsl", "lsr", KP_FWD_STORE);
    } else {
        x += n;
        z += n;
        if (blocks) KP_SHIFT_EIGHT(KP_REV_LOAD, "lsr", "lsl", KP_REV_STORE);
    }
#pragma clang loop unroll(full)
    for (int width = 4; width; width >>= 1) {
        if (!(n & width)) continue;
#pragma clang loop unroll(full)
        for (int i = 0; i < width; ++i) {
            if (left) {
                uint64_t value = *x++;
                *z++ = (value << count) | spill;
                spill = value >> reverse;
            } else {
                uint64_t value = *--x;
                *--z = (value >> count) | spill;
                spill = value << reverse;
            }
        }
    }
    return spill;
}
#undef KP_SHIFT_EIGHT
#undef KP_SHIFT_FOUR
#undef KP_REV_STORE
#undef KP_REV_LOAD
#undef KP_FWD_STORE
#undef KP_FWD_LOAD

/* For shifted overlap keep the original order, including the adjacent
 * read before each store on a zero shift. */
static inline uint64_t kp_word_shift(uint64_t *z, int64_t n, const uint64_t *x,
                                     uint64_t s, int left) {
    if (!n) return 0;
    const unsigned count = s & 63;
    if (count) {
        uintptr_t a = (uintptr_t)x, b = (uintptr_t)z;
        uintptr_t distance = a < b ? b - a : a - b;
        if (distance == 0 || distance >= (uint64_t)n * sizeof(*x))
            return kp_shift_spill(z, n, x, count, left);
    }
    const unsigned reverse = -count & 63;
    const int step = left ? -1 : 1;
    if (left) {
        x += n - 1;
        z += n - 1;
    }
    uint64_t current = *x;
    uint64_t out = count ? (left ? current >> reverse : current << reverse) : 0;
    // A group consumes the current word and four new words. The original
    // loop reads one ahead. A store reaching past that word but into this
    // group must remain interleaved with the reads. A negative distance
    // wraps to a large unsigned value and writes behind the traversal.
    const uintptr_t gap = left ? (uintptr_t)x - (uintptr_t)z : (uintptr_t)z - (uintptr_t)x;
    if (n > 4 && count && (gap <= sizeof(*x) || gap >= 5 * sizeof(*x))) {
#pragma clang loop unroll(disable)
        for (int64_t blocks = (n - 1) / 4; blocks; --blocks) {
            uint64_t a = x[step], b = x[2 * step];
            uint64_t c = x[3 * step], d = x[4 * step];
            z[0] = kp_word_shift_pair(current, a, count, reverse, left);
            z[step] = kp_word_shift_pair(a, b, count, reverse, left);
            z[2 * step] = kp_word_shift_pair(b, c, count, reverse, left);
            z[3 * step] = kp_word_shift_pair(c, d, count, reverse, left);
            x += 4 * step;
            z += 4 * step;
            current = d;
        }
        n = (n - 1) % 4 + 1;
    }
#pragma clang loop unroll(disable)
    for (int64_t rest = n - 1; rest; --rest) {
        x += step;
        uint64_t next = *x;
        *z = count ? kp_word_shift_pair(current, next, count, reverse, left) : current;
        current = next;
        z += step;
    }
    *z = left ? current << count : current >> count;
    return out;
}

#endif
