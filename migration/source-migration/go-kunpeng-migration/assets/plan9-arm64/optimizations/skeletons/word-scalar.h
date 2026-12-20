/* SPDX-License-Identifier: MulanPSL-2.0 */
#ifndef KP_WORD_SCALAR_H
#define KP_WORD_SCALAR_H

#include <stdint.h>

/* Use the entire input word on the first step, then only the one-bit
 * carry/borrow. Inputs are loaded together before the first store. */
#define KP_SCALAR_GROUP(FIRST, STEP, RESULT)              \
    __asm__(FIRST " %0, %0, %4\n\t"                       \
            STEP " %1, %1, xzr\n\t"                       \
            STEP " %2, %2, xzr\n\t"                       \
            STEP " %3, %3, xzr\n\t"                       \
            "cset %4, " RESULT                            \
            : "+&r"(a), "+&r"(b), "+&r"(c), "+&r"(d), "+&r"(y) : : "cc")

static inline uint64_t kp_word_scalar(uint64_t *z, int64_t n, const uint64_t *x,
                                      uint64_t y, int subtract) {
    int64_t i = 0;
#pragma clang loop unroll(disable)
    for (; i <= n - 4; i += 4) {
        uint64_t a = x[i], b = x[i+1], c = x[i+2], d = x[i+3];
        if (subtract)
            KP_SCALAR_GROUP("subs", "sbcs", "lo");
        else
            KP_SCALAR_GROUP("adds", "adcs", "hs");
        z[i] = a; z[i+1] = b; z[i+2] = c; z[i+3] = d;
    }
#pragma clang loop unroll(disable)
    for (; i < n; ++i) {
        uint64_t value = x[i];
        uint64_t result = subtract ? value - y : value + y;
        z[i] = result;
        y = subtract ? value < y : result < value;
    }
    return y;
}
#undef KP_SCALAR_GROUP

#endif
