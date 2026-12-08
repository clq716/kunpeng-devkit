#include <stdint.h>
#include "quant_ops.h"

uint64_t kp_vec_dot_u8_u4_dotprod(const uint8_t *q, int64_t qlen, const uint8_t *packed, int64_t plen) {
    int64_t half = qlen / 2;
    if (plen < half) half = plen;
    return kp_dot_u8_u4_dotprod(q, q + half, packed, half);
}
