#include <stdint.h>
#include "crypto_storage_ops.h"

/* c = a * b * u over GF(p)[u]/(u^2 + 2) (the generator satisfies u^2 = -2),
 * for elements a = (ax, ay), b = (bx, by), c = (cx, cy) stored as two
 * consecutive n-limb little-endian coordinates (x = the u^1 coordinate,
 * y = the u^0 coordinate):
 *   cx = ay*by - 2*ax*bx          (mod p)
 *   cy = -2*(ax*by + ay*bx)       (mod p)
 * Karatsuba shape with three base-field products, each fused with a
 * parameterized Montgomery wide reduction (REDC), so the result is the full
 * quadratic-extension product scaled by the generator u. The operation is
 * Montgomery-domain consistent: with a = aR, b = bR the result is (a*b*u)*R;
 * with canonical a, b the result is the Montgomery encoding of a*b*u.
 * Both output coordinates are canonical, 0 <= cx, cy < p.
 * Preconditions: 0 <= ax, ay, bx, by < p (or < 2p semi-reduced for the
 * modadd path, with canonical inputs the contract is met), p an odd
 * n-limb modulus with 4*p <= 2^(64n) (top-limb slack, so 2*p fits the limb
 * width and the Karatsuba product ta*tb < 4p^2 <= p*R stays inside the REDC
 * contract x < p*R), p0inv = -p[0]^-1 mod 2^64. w is a caller-owned scratch
 * of 9*n limbs laid out as wide[2n] r0[n] r1[n] r2[n] ta[n] tb[n] p2[n] t[n];
 * w is internal state only and never leaks into the result.
 * Constant-time: no data-dependent branches or memory access. c must be
 * disjoint from a, b, p and w (each c slot is written in place once its
 * operands are final). n = min(clen, alen, blen) / 2 floored to plen and to
 * wlen/9; n = 0 or an odd limb-count floor writes nothing. */
void Fp2MulAbUScalar(uint64_t *c, int64_t clen, const uint64_t *a, int64_t alen,
                     const uint64_t *b, int64_t blen, const uint64_t *p, int64_t plen,
                     uint64_t *w, int64_t wlen, uint64_t p0inv) {
    int64_t n = clen < alen ? clen : alen;
    if (blen < n) {
        n = blen;
    }
    n >>= 1;
    if (plen < n) {
        n = plen;
    }
    if ((wlen / 9) < n) {
        n = wlen / 9;
    }
    if (n <= 0) {
        return;
    }
    uint64_t *wide = w;         /* 2n limbs: one base-field wide product */
    uint64_t *r0 = w + 2 * n;   /* n limbs: ay*by, canonical */
    uint64_t *r1 = w + 3 * n;   /* n limbs: ax*bx, canonical */
    uint64_t *r2 = w + 4 * n;   /* n limbs: (ax+ay)*(bx+by), canonical */
    uint64_t *ta = w + 5 * n;   /* n limbs: ax+ay semi-reduced */
    uint64_t *tb = w + 6 * n;   /* n limbs: bx+by semi-reduced */
    uint64_t *p2 = w + 7 * n;   /* n limbs: literal 2*p, never reduced mod p */
    uint64_t *t = w + 8 * n;    /* n limbs: combination scratch */

    /* p2 = 2*p as an integer: plain add chain, the top-limb slack contract
     * keeps the carry-out at zero. A modular self-double would reduce this
     * to p and corrupt every semi-reduced correction below. */
    (void)kp_fp_add_chain_u64(p2, p, p, n);

    /* Karatsuba operands: ta = ax + ay, tb = bx + by, semi-reduced < 2p. */
    kp_fp_modadd_2p_u64(ta, a, a + n, p2, n);
    kp_fp_modadd_2p_u64(tb, b, b + n, p2, n);

    /* r1 = ax*bx: wide product, REDC back to the Montgomery domain,
     * canonicalize for the semi-reduced consumers below. The raw wide
     * primitive accumulates into z, so the 2n-limb buffer must be re-zeroed
     * before every call. */
    for (int64_t i = 0; i < 2 * n; i++) {
        wide[i] = 0;
    }
    kp_fp_mul_wide_u64(wide, a, b, n);
    kp_fp_mont_reduce_u64(r1, wide, p, n, p0inv);
    kp_fp_reduce_chain_u64(r1, p, n);

    /* r0 = ay*by. */
    for (int64_t i = 0; i < 2 * n; i++) {
        wide[i] = 0;
    }
    kp_fp_mul_wide_u64(wide, a + n, b + n, n);
    kp_fp_mont_reduce_u64(r0, wide, p, n, p0inv);
    kp_fp_reduce_chain_u64(r0, p, n);

    /* r2 = (ax+ay)*(bx+by); ta*tb < 4p^2 <= p*R by the slack contract. */
    for (int64_t i = 0; i < 2 * n; i++) {
        wide[i] = 0;
    }
    kp_fp_mul_wide_u64(wide, ta, tb, n);
    kp_fp_mont_reduce_u64(r2, wide, p, n, p0inv);
    kp_fp_reduce_chain_u64(r2, p, n);

    /* cx = r0 - 2*r1 mod p: two semi-reduced subtractions, then one
     * canonical final reduction; the second call aliases z with x exactly
     * (limb read before write). */
    kp_fp_modsub_2p_u64(c, r0, r1, p2, n);
    kp_fp_modsub_2p_u64(c, c, r1, p2, n);
    kp_fp_reduce_chain_u64(c, p, n);

    /* cy = -2*(r2 - r0 - r1) mod p: the Karatsuba cross term minus both
     * diagonal products, canonical, doubled, negated from an implicit zero
     * minuend (t == 0 stays 0, never p). */
    kp_fp_modsub_2p_u64(t, r2, r0, p2, n);
    kp_fp_modsub_2p_u64(t, t, r1, p2, n);
    kp_fp_reduce_chain_u64(t, p, n);
    kp_fp_moddouble_u64(c + n, t, p, n);
    kp_fp_neg_mod_u64(c + n, c + n, p, n);
}
