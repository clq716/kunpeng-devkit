/* SPDX-License-Identifier: MulanPSL-2.0 */
#include <stdint.h>

uint64_t kp_ordered_mul_add_word(uint64_t *z, int64_t n, const uint64_t *x, int64_t nx,
                                 uint64_t factor, uint64_t carry) {
    (void)nx;
    /* A write may change the very next x[i]. Keep each read and write together. */
    for (int64_t i = 0; i < n; ++i) {
        unsigned __int128 sum = (unsigned __int128)x[i] * factor + carry;
        z[i] = (uint64_t)sum;
        carry = (uint64_t)(sum >> 64);
    }
    return carry;
}
