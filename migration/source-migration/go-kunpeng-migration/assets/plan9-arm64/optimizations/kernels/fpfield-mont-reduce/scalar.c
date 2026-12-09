#include <stdint.h>
#include "crypto_storage_ops.h"

/* z[0..n) = x[0..2n) * R^-1 mod p over n little-endian 64-bit limbs with
 * R = 2^(64*n): parameterized Montgomery wide reduction (REDC). p is an odd
 * n-limb modulus (p[n-1] != 0) and p0inv = -p[0]^-1 mod 2^64 (the low word of
 * p[0] * p0inv is all ones). x enters read-only as 2n limbs under the wide
 * product contract x < p*R; the result is semi-reduced, z congruent to
 * x * R^-1 (mod p) with 0 <= z < 2*p, ready for kp_fp_reduce_chain_u64.
 * Constant-time: no data-dependent branches or memory access. z must be
 * disjoint from x and p; n = min(zlen, plen, xlen/2) and n = 0 writes nothing. */
void FpfieldMontReduceScalar(uint64_t *z, int64_t zlen, const uint64_t *x, int64_t xlen, const uint64_t *p, int64_t plen, uint64_t p0inv) {
    int64_t n = zlen < plen ? zlen : plen;
    if ((xlen >> 1) < n) {
        n = xlen >> 1;
    }
    if (n <= 0) {
        return;
    }
    kp_fp_mont_reduce_u64(z, x, p, n, p0inv);
}
