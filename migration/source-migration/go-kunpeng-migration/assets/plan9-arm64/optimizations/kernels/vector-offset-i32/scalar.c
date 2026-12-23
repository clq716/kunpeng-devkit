#include <stdint.h>
#include "elementwise_ops.h"

void OffsetI32Scalar(uint32_t *dst, int64_t dlen, const uint32_t *a, int64_t alen, uint32_t c, int64_t subtract) {
    kp_offset_u32_scalar(dst, a, subtract ? (0u - c) : c, dlen < alen ? dlen : alen);
}
