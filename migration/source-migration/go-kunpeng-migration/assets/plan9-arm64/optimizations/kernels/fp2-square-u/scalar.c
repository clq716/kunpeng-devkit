#include <stdint.h>
#include "crypto_storage_ops.h"

/* c = a^2 * u over GF(p)[u]/(u^2 + 2) (the generator satisfies u^2 = -2),
 * for a = (ax, ay), c = (cx, cy) stored as two consecutive n-limb
 * little-endian coordinates (x = the u^1 coordinate, y = the u^0
 * coordinate):
 *   cx = ay^2 - 2*ax^2            (mod p)
 *   cy = -4*ax*ay                 (mod p)
 * Complex-squaring shape with two base-field products, each fused with a
 * parameterized Montgomery wide reduction (REDC):
 *   ta = ax + ay, tb = ay - 2*ax, r1 = ta*tb = ay^2 - 2*ax^2 - ax*ay,
 *   r2 = ax*ay, so cx = r1 + r2 and cy = -(4*r2).
 * Montgomery-domain consistent: with a = aR the result is (a^2*u)*R.
 * Both output coordinates are canonical, 0 <= cx, cy < p.
 * Preconditions: 0 <= ax, ay < p (canonical), p an odd n-limb modulus with
 * 4*p <= 2^(64n) (top-limb slack, so ta*tb < 4p^2 <= p*R stays inside the
 * REDC contract x < p*R), p0inv = -p[0]^-1 mod 2^64. w is a caller-owned
 * scratch of 8*n limbs laid out as wide[2n] ta[n] tb[n] r1[n] r2[n] td[n]
 * p2[n]; w is internal state only and never leaks into the result.
 * Constant-time: no data-dependent branches or memory access. c must be
 * disjoint from a, p and w (each c slot is written in place once its
 * operands are final). n = min(clen, alen) / 2 floored to plen and to
 * wlen/8; n = 0 or an odd limb-count floor writes nothing. */
void Fp2SquareUScalar(uint64_t *c, int64_t clen, const uint64_t *a, int64_t alen,
                      const uint64_t *p, int64_t plen, uint64_t *w, int64_t wlen,
                      uint64_t p0inv) {
    int64_t n = clen < alen ? clen : alen;
    n >>= 1;
    if (plen < n) {
        n = plen;
    }
    if ((wlen / 8) < n) {
        n = wlen / 8;
    }
    if (n <= 0) {
        return;
    }
    uint64_t *wide = w;         /* 2n limbs: one base-field wide product */
    uint64_t *ta = w + 2 * n;   /* n limbs: ax+ay, semi-reduced */
    uint64_t *tb = w + 3 * n;   /* n limbs: ay-2*ax, semi-reduced */
    uint64_t *r1 = w + 4 * n;   /* n limbs: ta*tb, canonical */
    uint64_t *r2 = w + 5 * n;   /* n limbs: ax*ay, canonical */
    uint64_t *td = w + 6 * n;   /* n limbs: canonical double scratch */
    uint64_t *p2 = w + 7 * n;   /* n limbs: literal 2*p, never reduced mod p */

    /* p2 = 2*p as an integer: plain add chain, the top-limb slack contract
     * keeps the carry-out at zero. A modular self-double would reduce this
     * to p and corrupt every semi-reduced correction below. */
    (void)kp_fp_add_chain_u64(p2, p, p, n);

    /* ta = ax + ay, semi-reduced < 2p (both inputs canonical). */
    kp_fp_modadd_2p_u64(ta, a, a + n, p2, n);

    /* td = 2*ax mod p canonical (moddouble requires a canonical input),
     * then tb = ay - td = ay - 2*ax, semi-reduced < 2p. The source field
     * code doubles first and subtracts second; keep that order. */
    kp_fp_moddouble_u64(td, a, p, n);
    kp_fp_modsub_2p_u64(tb, a + n, td, p2, n);

    /* r1 = ta*tb: wide product, REDC back to the Montgomery domain,
     * canonicalized for the semi-reduced consumers below. The raw wide
     * primitive accumulates into z, so the 2n-limb buffer must be re-zeroed
     * before every call. ta*tb < 4p^2 <= p*R by the slack contract. */
    for (int64_t i = 0; i < 2 * n; i++) {
        wide[i] = 0;
    }
    kp_fp_mul_wide_u64(wide, ta, tb, n);
    kp_fp_mont_reduce_u64(r1, wide, p, n, p0inv);
    kp_fp_reduce_chain_u64(r1, p, n);

    /* r2 = ax*ay, canonical. */
    for (int64_t i = 0; i < 2 * n; i++) {
        wide[i] = 0;
    }
    kp_fp_mul_wide_u64(wide, a, a + n, n);
    kp_fp_mont_reduce_u64(r2, wide, p, n, p0inv);
    kp_fp_reduce_chain_u64(r2, p, n);

    /* cx = r1 + r2 = ay^2 - 2*ax^2 mod p: semi-reduced sum then one
     * canonical final reduction. c is written only now; a is no longer
     * read after this point. */
    kp_fp_modadd_2p_u64(c, r1, r2, p2, n);
    kp_fp_reduce_chain_u64(c, p, n);

    /* cy = -4*ax*ay mod p: canonical double twice, then negate from an
     * implicit zero minuend (a zero coordinate stays 0, never p). Both
     * doubles consume canonical inputs: r2 is canonical, and the first
     * double's output is canonical by its own contract, so no semi-reduced
     * value ever reaches the negate. */
    kp_fp_moddouble_u64(td, r2, p, n);
    kp_fp_moddouble_u64(c + n, td, p, n);
    kp_fp_neg_mod_u64(c + n, c + n, p, n);
}
