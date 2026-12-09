#include <stdint.h>
#include "crypto_storage_ops.h"

/* x = x mod p over n little-endian 64-bit limbs: the field element x
 * satisfies 0 <= x < 2*p on entry and 0 <= x < p on return. p points
 * to the n-limb little-endian modulus constant and is read-only.
 * Constant-time: no data-dependent branches or memory access. The
 * update is strictly in place (x is both source and destination). */
void FpfieldReduce2pScalar(uint64_t *x, int64_t xlen, const uint64_t *p, int64_t plen) {
    int64_t n = xlen < plen ? xlen : plen;
    kp_fp_reduce_chain_u64(x, p, n);
}
