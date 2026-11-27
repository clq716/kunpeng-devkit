#include "match_ops.h"
int64_t bounded_first_diff_neon(const uint8_t *a, int64_t alen, const uint8_t *b, int64_t blen) {
    int64_t n = alen < blen ? alen : blen;
    return kp_match_len_neon(a, b, n);
}
