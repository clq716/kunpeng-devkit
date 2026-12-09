#include <stdint.h>
#include "crypto_storage_ops.h"

uint64_t BigintAddmulCarryScalar(uint64_t *z, int64_t zlen, const uint64_t *x, int64_t xlen, uint64_t y) {
    int64_t n = zlen < xlen ? zlen : xlen;
    return kp_bigint_addmul_carry_u64(z, x, n, y);
}
