#include <stdint.h>
#include "crypto_storage_ops.h"

/* z = x - y over double-width little-endian 64-bit limb arrays with a
 * branch-free conditional prime add-back on final borrow: the n-limb prime
 * p is added into the upper half (limbs [n, 2n)), i.e. p * 2^(64*n) is added
 * when x < y as 2n-limb integers, and the final carry of the correction add
 * is discarded (upstream wrap semantics). Entry derives n at runtime:
 * wide_width = min(zlen, xlen, ylen), n = min(wide_width/2, plen); wide
 * operands are even-length and p fills the upper half under the contract.
 * Limbs beyond the derived width are never read or written. Constant-time:
 * no data-dependent branches or memory access. z may alias x or y exactly. */
void FpfieldWidesubPScalar(uint64_t *z, int64_t zlen, const uint64_t *x, int64_t xlen, const uint64_t *y, int64_t ylen, const uint64_t *p, int64_t plen) {
    int64_t w = zlen < xlen ? zlen : xlen;
    if (ylen < w) {
        w = ylen;
    }
    int64_t n = w / 2;
    if (plen < n) {
        n = plen;
    }
    kp_fp_widesub_p_u64(z, x, y, p, n);
}
