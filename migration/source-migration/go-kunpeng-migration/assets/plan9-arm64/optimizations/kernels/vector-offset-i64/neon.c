#include <stdint.h>
#include "elementwise_ops.h"

void OffsetI64NEON(uint64_t *dst, int64_t dlen, const uint64_t *a, int64_t alen, uint64_t c, int64_t subtract) {
    kp_offset_u64_neon(dst, a, subtract ? (0u - c) : c, dlen < alen ? dlen : alen);
}
