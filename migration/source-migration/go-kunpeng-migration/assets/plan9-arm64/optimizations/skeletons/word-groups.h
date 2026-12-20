/* SPDX-License-Identifier: MulanPSL-2.0 */
#ifndef KP_WORD_GROUPS_H
#define KP_WORD_GROUPS_H

#include <stdint.h>

/* Keep the carry flag live across groups. CBZ/CBNZ and SUB do not touch it.
 * Read four pairs before each group store, then handle the tail in order.
 * The output and either input may point into the same allocation. */
#define KP_FOUR(STEP)                                                         \
        "ldp %[a], %[b], [%[x]], #32\n\t"                                     \
        "ldp %[c], %[d], [%[x], #-16]\n\t"                                    \
        "ldp %[e], %[f], [%[y]], #32\n\t"                                     \
        "ldp %[g], %[h], [%[y], #-16]\n\t"                                    \
        STEP " %[a], %[a], %[e]\n\t"                                          \
        STEP " %[b], %[b], %[f]\n\t"                                          \
        STEP " %[c], %[c], %[g]\n\t"                                          \
        STEP " %[d], %[d], %[h]\n\t"                                          \
        "stp %[a], %[b], [%[z]], #32\n\t"                                     \
        "stp %[c], %[d], [%[z], #-16]\n\t"

#define KP_ONE(STEP)                                                          \
        "ldr %[a], [%[x]], #8\n\t"                                            \
        "ldr %[e], [%[y]], #8\n\t"                                            \
        STEP " %[a], %[a], %[e]\n\t"                                          \
        "str %[a], [%[z]], #8\n\t"

#define KP_WORD_CHAIN(INIT, STEP, RESULT)                                      \
    __asm__ volatile(                                                         \
        INIT " xzr, xzr, xzr\n\t"                                             \
        "tbz %[groups], #0, 5f\n\t"                                           \
        KP_FOUR(STEP)                                                         \
        "5:\n\t"                                                              \
        "lsr %[groups], %[groups], #1\n\t"                                    \
        "cbz %[groups], 2f\n\t"                                               \
        "1:\n\t"                                                              \
        KP_FOUR(STEP)                                                         \
        KP_FOUR(STEP)                                                         \
        "sub %[groups], %[groups], #1\n\t"                                    \
        "cbnz %[groups], 1b\n\t"                                              \
        "2:\n\t"                                                              \
        "tbz %[length], #1, 3f\n\t"                                          \
        KP_ONE(STEP)                                                          \
        KP_ONE(STEP)                                                          \
        "3:\n\t"                                                              \
        "tbz %[length], #0, 4f\n\t"                                          \
        KP_ONE(STEP)                                                          \
        "4:\n\t"                                                              \
        "cset %[a], " RESULT                                                  \
        : [x] "+&r"(x), [y] "+&r"(y), [z] "+&r"(z),                          \
          [groups] "+&r"(groups),                                             \
          [a] "=&r"(a), [b] "=&r"(b), [c] "=&r"(c), [d] "=&r"(d),            \
          [e] "=&r"(e), [f] "=&r"(f), [g] "=&r"(g), [h] "=&r"(h)            \
        : [length] "r"(n) : "cc", "memory")

static inline uint64_t kp_word_groups(uint64_t *z, int64_t n, const uint64_t *x,
                                      const uint64_t *y, int subtract) {
    uint64_t groups = (uint64_t)n >> 2;
    uint64_t a, b, c, d, e, f, g, h;
    if (subtract)
        KP_WORD_CHAIN("subs", "sbcs", "lo");
    else
        KP_WORD_CHAIN("adds", "adcs", "hs");
    return a;
}
#undef KP_WORD_CHAIN
#undef KP_FOUR
#undef KP_ONE

#endif
