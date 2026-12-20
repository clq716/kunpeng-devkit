/* SPDX-License-Identifier: MulanPSL-2.0 */
#include "word-scalar.h"

uint64_t kp_ordered_add_word(uint64_t *z, int64_t n, const uint64_t *x, int64_t nx, uint64_t y) {
    (void)nx;
    return kp_word_scalar(z, n, x, y, 0);
}
