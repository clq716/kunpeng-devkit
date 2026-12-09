#include <stdint.h>
#include "mem_ops.h"

uint8_t EqualBytesScalar(const uint8_t *a, int64_t alen, const uint8_t *b, int64_t blen) {
    if (alen != blen) return 0;
    if (alen <= 0) return 1;
    return kp_memcmp_inline(a, b, alen) == 0 ? 1 : 0;
}
