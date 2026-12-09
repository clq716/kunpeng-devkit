#include <stdint.h>
#include "quant_ops.h"

uint64_t kp_vec_l2_u8_dotprod(const uint8_t *a, int64_t alen, const uint8_t *b, int64_t blen) {
    int64_t n = alen < blen ? alen : blen;
    return kp_l2_sq_u8_dotprod(a, b, n);
}
