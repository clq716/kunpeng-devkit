/* SPDX-License-Identifier: MulanPSL-2.0 */
#include "word-groups.h"

uint64_t kp_ordered_add_words(uint64_t *z, int64_t n, const uint64_t *x, int64_t nx,
                           const uint64_t *y, int64_t ny) {
    (void)nx;
    (void)ny;
    return kp_word_groups(z, n, x, y, 0);
}
