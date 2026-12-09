#include <stdint.h>
#include "numeric_ops.h"

uint64_t BitsetAndPopcountSVE(const uint8_t *a, int64_t alen, const uint8_t *b, int64_t blen) {
    int64_t n = alen < blen ? alen : blen;
    return kp_bitset_and_popcount_sve(a, b, n);
}
