#include <stdint.h>
#include "numeric_ops.h"

int64_t DotI8NEON(const int8_t *a, int64_t alen, const int8_t *b, int64_t blen) {
    int64_t n = alen < blen ? alen : blen;
    return kp_dot_i8_neon(a, b, n);
}
