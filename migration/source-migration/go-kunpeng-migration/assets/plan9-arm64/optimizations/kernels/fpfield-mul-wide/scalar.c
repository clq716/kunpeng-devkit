#include <stdint.h>
#include "crypto_storage_ops.h"

/* z[0..2n) = x[0..n) * y[0..n): n-limb schoolbook wide product into a
 * caller-owned double-width buffer. The entry zeroes all 2n limbs of z first
 * so the raw primitive's pre-zeroed-buffer precondition is met at the
 * boundary; n = min(xlen, ylen, zlen/2) and n = 0 writes nothing.
 * Constant-time: no data-dependent branches. z must be disjoint from x and y. */
void FpfieldMulWideScalar(uint64_t *z, int64_t zlen, const uint64_t *x, int64_t xlen, const uint64_t *y, int64_t ylen) {
    int64_t n = xlen < ylen ? xlen : ylen;
    if ((zlen >> 1) < n) {
        n = zlen >> 1;
    }
    for (int64_t i = 0; i < 2 * n; i++) {
        z[i] = 0;
    }
    kp_fp_mul_wide_u64(z, x, y, n);
}
