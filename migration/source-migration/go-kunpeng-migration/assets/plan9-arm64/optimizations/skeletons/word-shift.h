/* SPDX-License-Identifier: MulanPSL-2.0 */
#ifndef KP_WORD_SHIFT_H
#define KP_WORD_SHIFT_H

#include <stdint.h>

static inline uint64_t kp_word_shift_pair(uint64_t a, uint64_t b, unsigned count,
                                          unsigned reverse, int left) {
    return left ? (a << count) | (b >> reverse)
                : (a >> count) | (b << reverse);
}

/* Read the adjacent input before each store, even for zero displacement.
 * In particular a shifted overlap need not behave like memmove. */
static inline uint64_t kp_word_shift(uint64_t *z, int64_t n, const uint64_t *x,
                                     uint64_t s, int left) {
    if (!n) return 0;
    const unsigned count = s & 63;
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
