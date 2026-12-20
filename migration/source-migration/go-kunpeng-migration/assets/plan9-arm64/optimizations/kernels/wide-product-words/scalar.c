/* SPDX-License-Identifier: MulanPSL-2.0 */
#include <stdint.h>

struct kp_word_product {
    uint64_t hi;
    uint64_t lo;
};

struct kp_word_product kp_wide_product_words(uint64_t x, uint64_t y) {
    unsigned __int128 product = (unsigned __int128)x * y;
    return (struct kp_word_product){(uint64_t)(product >> 64), (uint64_t)product};
}
