#include <stdint.h>
#include "crypto_storage_ops.h"

/* Complete projective point addition on short Weierstrass curves with
 * j-invariant 0 (a = 0): c = a + b over Fp, Algorithm 7 of
 * "Complete addition formulas for prime order elliptic curves" (eprint
 * 2015/1060). One uniform branch-free code path covers every input pair,
 * including a == b, a == -b (result at infinity, z == 0) and operands at
 * infinity (z == 0), with no special cases or secret-dependent branches.
 * Points are (x, y, z) triples of n-limb little-endian field elements laid
 * out consecutively: a[0..n) = ax, a[n..2n) = ay, a[2n..3n) = az, likewise
 * for b; the output c holds cx, cy, cz in the same layout (3n limbs).
 * All coordinates share one Montgomery encoding (value * R mod p with
 * R = 2^(64*n)); b3 = 3*curve_b in the same encoding; p0inv = -p[0]^-1 mod
 * 2^64. The curve identity (p, b3) enters only as parameters, so the kernel
 * is curve-agnostic. Every field value is kept canonical (0 <= v < p) with
 * no top-limb slack required (p < 2^(64*n) suffices).
 * scratch is caller-owned workspace of at least 11*n limbs (five n-limb
 * temporaries, three n-limb result coordinates, a 2n-limb wide product and an
 * n-limb reduction buffer); it keeps the NOSPLIT frame free of large stack
 * arrays. Precondition: n = min(clen/3, alen/3, blen/3, plen, b3len, slen/11);
 * n <= 0 writes nothing. c may exactly alias a or b (all reads precede the
 * final stores); other overlaps are out of contract; p and b3 are read-only.
 * Constant-time. */
#ifndef KP_CURVE_ADD_MAX_LIMBS
#define KP_CURVE_ADD_MAX_LIMBS 8
#endif

/* z = x + y mod p, canonical, no top-limb slack: primary add, one
 * conditional subtract of p with the self-add carry folded into the borrow
 * test, masked add-back. Requires 0 <= x, y < p. */
static void curve_add_fp_add(uint64_t *z, const uint64_t *x, const uint64_t *y,
                             const uint64_t *p, int64_t n) {
    uint64_t carry = kp_fp_add_chain_u64(z, x, y, n);
    uint64_t borrow = kp_fp_sub_chain_u64(z, z, p, n);
    uint64_t mask = kp_fp_borrow_mask_u64(borrow & (carry ^ 1u));
    (void)kp_fp_add_masked_chain_u64(z, p, mask, n);
}

/* z = x - y mod p, canonical: borrow expanded into a masked add-back of p.
 * Requires 0 <= x, y < p. */
static void curve_add_fp_sub(uint64_t *z, const uint64_t *x, const uint64_t *y,
                             const uint64_t *p, int64_t n) {
    uint64_t borrow = kp_fp_sub_chain_u64(z, x, y, n);
    uint64_t mask = kp_fp_borrow_mask_u64(borrow);
    (void)kp_fp_add_masked_chain_u64(z, p, mask, n);
}

/* r = x * y * R^-1 mod p in the shared Montgomery encoding, canonical
 * (0 <= r < p): schoolbook wide product, parameterized REDC reduction, one
 * conditional subtract to canonical form. r may alias x or y; wide (2n
 * limbs) and red (n limbs) are scratch disjoint from everything else. */
static void curve_add_fp_mul(uint64_t *r, const uint64_t *x, const uint64_t *y,
                             const uint64_t *p, int64_t n, uint64_t p0inv,
                             uint64_t *wide, uint64_t *red) {
    for (int64_t i = 0; i < 2 * n; i++) {
        wide[i] = 0;
    }
    kp_fp_mul_wide_u64(wide, x, y, n);
    kp_fp_mont_reduce_u64(red, wide, p, n, p0inv);
    kp_fp_reduce_chain_u64(red, p, n);
    kp_fp_copy_limb_u64(r, red, n);
}

void CurvePointAddCompleteScalar(uint64_t *c, int64_t clen,
                                 const uint64_t *a, int64_t alen,
                                 const uint64_t *b, int64_t blen,
                                 const uint64_t *b3, int64_t b3len,
                                 const uint64_t *p, int64_t plen,
                                 const uint64_t *scratch, int64_t slen,
                                 uint64_t p0inv) {
    int64_t n = clen / 3;
    if ((alen / 3) < n) {
        n = alen / 3;
    }
    if ((blen / 3) < n) {
        n = blen / 3;
    }
    if (plen < n) {
        n = plen;
    }
    if (b3len < n) {
        n = b3len;
    }
    if ((slen / 11) < n) {
        n = slen / 11;
    }
    if (n <= 0) {
        return;
    }
    uint64_t *t0 = (uint64_t *)scratch;          /* [0,n) */
    uint64_t *t1 = (uint64_t *)scratch + n;      /* [n,2n) */
    uint64_t *t2 = (uint64_t *)scratch + 2 * n;  /* [2n,3n) */
    uint64_t *t3 = (uint64_t *)scratch + 3 * n;  /* [3n,4n) */
    uint64_t *t4 = (uint64_t *)scratch + 4 * n;  /* [4n,5n) */
    uint64_t *x3 = (uint64_t *)scratch + 5 * n;  /* [5n,6n) */
    uint64_t *y3 = (uint64_t *)scratch + 6 * n;  /* [6n,7n) */
    uint64_t *z3 = (uint64_t *)scratch + 7 * n;  /* [7n,8n) */
    uint64_t *wide = (uint64_t *)scratch + 8 * n;/* [8n,10n) */
    uint64_t *red = (uint64_t *)scratch + 10 * n;/* [10n,11n) */

    curve_add_fp_mul(t0, a, b, p, n, p0inv, wide, red);         /* t0 := X1*X2 */
    curve_add_fp_mul(t1, a + n, b + n, p, n, p0inv, wide, red); /* t1 := Y1*Y2 */
    curve_add_fp_mul(t2, a + 2 * n, b + 2 * n, p, n, p0inv, wide, red); /* t2 := Z1*Z2 */

    curve_add_fp_add(t3, a, a + n, p, n);                       /* t3 := X1 + Y1 */
    curve_add_fp_add(red, b, b + n, p, n);                      /* red := X2 + Y2 */
    curve_add_fp_mul(t3, t3, red, p, n, p0inv, wide, red);      /* t3 := (X1+Y1)(X2+Y2) */
    curve_add_fp_sub(t3, t3, t0, p, n);
    curve_add_fp_sub(t3, t3, t1, p, n);                         /* t3 := X1*Y2 + X2*Y1 */

    curve_add_fp_add(t4, a + n, a + 2 * n, p, n);               /* t4 := Y1 + Z1 */
    curve_add_fp_add(red, b + n, b + 2 * n, p, n);              /* red := Y2 + Z2 */
    curve_add_fp_mul(t4, t4, red, p, n, p0inv, wide, red);      /* t4 := (Y1+Z1)(Y2+Z2) */
    curve_add_fp_sub(t4, t4, t1, p, n);
    curve_add_fp_sub(t4, t4, t2, p, n);                         /* t4 := Y1*Z2 + Y2*Z1 */

    curve_add_fp_add(x3, a, a + 2 * n, p, n);                   /* x3 := X1 + Z1 */
    curve_add_fp_add(red, b, b + 2 * n, p, n);                  /* red := X2 + Z2 */
    curve_add_fp_mul(x3, x3, red, p, n, p0inv, wide, red);      /* x3 := (X1+Z1)(X2+Z2) */
    curve_add_fp_sub(x3, x3, t0, p, n);
    curve_add_fp_sub(x3, x3, t2, p, n);                         /* x3 := X1*Z2 + X2*Z1 */

    (void)kp_fp_moddouble_u64(red, t0, p, n);                   /* red := 2*X1*X2 */
    curve_add_fp_add(t0, red, t0, p, n);                        /* t0 := 3*X1*X2 */
    curve_add_fp_mul(t2, b3, t2, p, n, p0inv, wide, red);       /* t2 := 3b*Z1*Z2 */

    curve_add_fp_add(z3, t1, t2, p, n);                         /* z3 := Y1*Y2 + 3b*Z1*Z2 */
    curve_add_fp_sub(t1, t1, t2, p, n);                         /* t1 := Y1*Y2 - 3b*Z1*Z2 */
    curve_add_fp_mul(y3, b3, x3, p, n, p0inv, wide, red);       /* y3 := 3b*(X1*Z2 + X2*Z1) */
    curve_add_fp_mul(x3, t4, y3, p, n, p0inv, wide, red);       /* x3 := 3b(Y1*Z2+Y2*Z1)(X1*Z2+X2*Z1) */
    curve_add_fp_mul(red, t3, t1, p, n, p0inv, wide, red);      /* red := (X1*Y2+X2*Y1)(Y1*Y2-3b*Z1*Z2) */
    curve_add_fp_sub(x3, red, x3, p, n);                        /* x3 := red - x3, final X3 */

    curve_add_fp_mul(y3, y3, t0, p, n, p0inv, wide, red);       /* y3 := 9b*X1*X2*(X1*Z2+X2*Z1) */
    curve_add_fp_mul(red, t1, z3, p, n, p0inv, wide, red);      /* red := (Y1*Y2-3b*Z1*Z2)(Y1*Y2+3b*Z1*Z2) */
    curve_add_fp_add(y3, red, y3, p, n);                        /* y3 := red + y3, final Y3 */

    curve_add_fp_mul(t0, t0, t3, p, n, p0inv, wide, red);       /* t0 := 3*X1*X2*(X1*Y2+X2*Y1) */
    curve_add_fp_mul(red, z3, t4, p, n, p0inv, wide, red);      /* red := (Y1*Z2+Y2*Z1)(Y1*Y2+3b*Z1*Z2) */
    curve_add_fp_add(z3, red, t0, p, n);                        /* z3 := red + t0, final Z3 */

    for (int64_t i = 0; i < n; i++) {
        c[i] = x3[i];
        c[n + i] = y3[i];
        c[2 * n + i] = z3[i];
    }
}
