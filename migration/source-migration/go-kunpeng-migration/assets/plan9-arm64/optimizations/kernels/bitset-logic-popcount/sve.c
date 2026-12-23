#include <stdint.h>
#include "elementwise_ops.h"

uint64_t BitsetLogicPopcountSVE(const uint8_t *a, int64_t alen, const uint8_t *b, int64_t blen, int64_t op) {
    return kp_logic_popcount_sve(a, b, alen < blen ? alen : blen, op);
}
