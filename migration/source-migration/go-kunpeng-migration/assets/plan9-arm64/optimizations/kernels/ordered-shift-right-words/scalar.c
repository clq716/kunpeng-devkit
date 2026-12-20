/* SPDX-License-Identifier: MulanPSL-2.0 */
#include "word-shift.h"

uint64_t kp_ordered_shift_right_words(uint64_t *z, int64_t n, const uint64_t *x, int64_t nx, uint64_t s) {
    (void)nx;
    return kp_word_shift(z, n, x, s, 0);
}
