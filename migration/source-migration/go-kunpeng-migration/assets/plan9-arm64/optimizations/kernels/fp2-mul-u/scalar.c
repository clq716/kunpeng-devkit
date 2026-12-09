#include <stdint.h>
#include "crypto_storage_ops.h"

/* c = a * u over GF(p)[u]/(u^2 + 2) (the generator satisfies u^2 = -2), for
 * elements a = (ax, ay) and c = (cx, cy) stored as two consecutive n-limb
 * little-endian coordinates:
 *   cx = ay                       (the u^0 coordinate passes through untouched)
 *   cy = (-2 * ax) mod p          (the u^1 coordinate doubles then negates)
 * Both steps are canonical: 0 <= cy < p. The multiply is encoding-agnostic:
 * it is correct for Montgomery-encoded inputs as long as p is the modulus of
 * the encoded representation (negation p - x is representation-preserving).
 * Precondition: 0 <= ax < p and p < 2^(64*n); no top-limb slack required,
 * the self-add carry of the double participates in the correction.
 * Constant-time: no data-dependent branches or memory access. c must be
 * disjoint from a (in-place c == a would overwrite ax before it is consumed);
 * p is read-only. n = min(clen, alen) / 2 floored to plen; n = 0 or an odd
 * limb count floor writes nothing beyond the floored prefix. */
void Fp2MulUScalar(uint64_t *c, int64_t clen, const uint64_t *a, int64_t alen, const uint64_t *p, int64_t plen) {
    int64_t n2 = clen < alen ? clen : alen;
    int64_t n = n2 >> 1;
    if (plen < n) {
        n = plen;
    }
    if (n <= 0) {
        return;
    }
    /* cy: t = 2 * ax mod p, then cy = -t mod p (t == 0 stays 0). */
    kp_fp_moddouble_u64(c + n, a, p, n);
    kp_fp_neg_mod_u64(c + n, c + n, p, n);
    /* cx: ay passes through untouched. */
    for (int64_t i = 0; i < n; i++) {
        c[i] = a[n + i];
    }
}
