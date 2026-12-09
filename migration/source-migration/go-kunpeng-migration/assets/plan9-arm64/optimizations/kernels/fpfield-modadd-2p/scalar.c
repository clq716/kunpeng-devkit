#include <stdint.h>
#include "crypto_storage_ops.h"

/* z = x + y with semi-reduced modular correction over n little-endian
 * 64-bit limbs: result satisfies z == (x+y) mod 2p, hence z congruent to
 * x + y (mod p) with 0 <= z < 2*p.
 * Precondition: 0 <= x,y < 2*p and 4*p <= 2^(64*n); p2 points to the
 * n-limb little-endian constant 2*p.
 * Constant-time: no data-dependent branches. z may alias x or y exactly. */
void FpfieldModadd2pScalar(uint64_t *z, int64_t zlen, const uint64_t *x, int64_t xlen, const uint64_t *y, int64_t ylen, const uint64_t *p2, int64_t p2len) {
    int64_t n = zlen < xlen ? zlen : xlen;
    if (ylen < n) {
        n = ylen;
    }
    if (p2len < n) {
        n = p2len;
    }
    kp_fp_modadd_2p_u64(z, x, y, p2, n);
}
