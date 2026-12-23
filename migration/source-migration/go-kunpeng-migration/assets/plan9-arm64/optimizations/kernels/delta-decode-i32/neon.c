#include <stdint.h>
#include "sequence_ops.h"

uint32_t DeltaDecodeI32NEON(uint32_t *dst, int64_t dlen, const uint32_t *src, int64_t slen, uint32_t bias, uint32_t prev) {
    return kp_delta_decode_u32_neon(dst, src, dlen < slen ? dlen : slen, bias, prev);
}
