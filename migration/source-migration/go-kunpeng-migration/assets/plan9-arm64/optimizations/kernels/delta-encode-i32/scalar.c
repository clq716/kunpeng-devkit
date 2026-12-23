#include <stdint.h>
#include "sequence_ops.h"

uint32_t DeltaEncodeI32Scalar(uint32_t *dst, int64_t dlen, const uint32_t *src, int64_t slen, uint32_t prev) {
    return kp_delta_encode_u32_scalar(dst, src, dlen < slen ? dlen : slen, prev);
}
