#include <stdint.h>
#include "sequence_ops.h"

uint64_t DeltaEncodeI64NEON(uint64_t *dst, int64_t dlen, const uint64_t *src, int64_t slen, uint64_t prev) {
    return kp_delta_encode_u64_neon(dst, src, dlen < slen ? dlen : slen, prev);
}
