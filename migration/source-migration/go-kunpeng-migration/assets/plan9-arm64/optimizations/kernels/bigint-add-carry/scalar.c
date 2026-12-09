#include <stdint.h>
#include "crypto_storage_ops.h"

uint64_t BigintAddCarryScalar(uint64_t *z, int64_t zlen, const uint64_t *x, int64_t xlen, const uint64_t *y, int64_t ylen, uint64_t carry) {
    int64_t n = zlen < xlen ? zlen : xlen;
    if (ylen < n) {
        n = ylen;
    }
    return kp_bigint_add_carry_u64(z, x, y, n, carry);
}
