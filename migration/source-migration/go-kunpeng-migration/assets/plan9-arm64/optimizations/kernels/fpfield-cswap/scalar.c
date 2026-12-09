#include <stdint.h>
#include "crypto_storage_ops.h"

/* Constant-time conditional swap of two n-limb little-endian arrays: a
 * nonzero choice exchanges both arrays limb-wise, choice == 0 leaves both
 * unchanged. No data-dependent branches. x and y may alias exactly (the
 * swap then is the identity); shorter-of-the-two governs the limb count. */
void FpfieldCswapScalar(uint64_t *x, int64_t xlen, uint64_t *y, int64_t ylen, uint8_t choice) {
    int64_t n = xlen < ylen ? xlen : ylen;
    kp_fp_cswap_mask_u64(x, y, n, (uint64_t)choice);
}
