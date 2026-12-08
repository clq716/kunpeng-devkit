#include <stdint.h>
#include "match_ops.h"

int64_t CompareBytesScalar(const uint8_t *a, int64_t alen, const uint8_t *b, int64_t blen) {
    int64_t n = alen < blen ? alen : blen;
    int64_t idx = kp_match_len_scalar(a, b, n);
    if (idx < n) return a[idx] < b[idx] ? -1 : 1;
    return alen < blen ? -1 : (alen > blen ? 1 : 0);
}
