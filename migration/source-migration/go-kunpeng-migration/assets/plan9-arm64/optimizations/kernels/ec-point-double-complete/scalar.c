#include <stdint.h>
#include "crypto_storage_ops.h"

/* Exception-free projective point doubling on a short Weierstrass curve with
 * j-invariant 0 (curve parameter a = 0): c = (X3:Y3:Z3) = 2 * a for the input
 * point a = (X:Y:Z), both stored as three consecutive n-limb little-endian
 * coordinates. The sequence is the parameterized form of the complete
 * doubling formula for prime order j-invariant 0 curves (eprint 2015/1060,
 * Algorithm 9):
 *   t0 = Y^2;  Z3 = 8*t0;  t1 = Y*Z;  t2 = 3b*Z^2;  X3 = t2*Z3;
 *   Y3 = t0 + t2;  Z3 = t1*Z3;  t2 = 3*t2;  t0 = t0 - t2;  Y3 = t0*Y3;
 *   Y3 = X3 + Y3;  t1 = X*Y;  X3 = t0*t1;  X3 = 2*X3
 * The formula is total and branch-free: there is no infinity or corner-case
 * special case, a = (X:Y:0) yields the projective point at infinity, and the
 * output is a valid projective triple for every input triple.
 * threeB is the curve constant 3*b (never b) in the same encoding as the
 * coordinates and p; the field multiply is parameterized Montgomery
 * multiplication, so the kernel is encoding-agnostic as long as every input
 * shares one encoding. Every intermediate is canonical (0 <= v < p): each
 * multiply is wide-multiply + Montgomery wide-reduce (semi-reduced < 2p) +
 * one masked conditional subtract; adds, subs and doubles fold the carry or
 * borrow into the masked correction, so no top-limb slack is required and
 * any odd modulus p < 2^(64*n) works.
 * scratch layout (caller-owned, no heap): [t0 (n) | t1 (n) | t2 (n) | wide
 * product (2n)] = 5n limbs. n = min(clen/3, alen/3, blen, plen, slen/5);
 * n = 0 writes nothing. c must be disjoint from a: in-place c == a would
 * overwrite the source coordinates before they are consumed. p, a and
 * threeB are read-only. Constant-time: no data-dependent branches or memory
 * access. */
static void fp_mul_canonical(uint64_t *z, const uint64_t *x, const uint64_t *y,
                             const uint64_t *p, int64_t n, uint64_t p0inv, uint64_t *wide) {
    for (int64_t i = 0; i < 2 * n; i++) {
        wide[i] = 0;
    }
    kp_fp_mul_wide_u64(wide, x, y, n);            /* wide = x*y, x*y < p*R */
    kp_fp_mont_reduce_u64(z, wide, p, n, p0inv);  /* z = x*y*R^-1 mod p, semi-reduced z < 2p */
    kp_fp_reduce_chain_u64(z, p, n);              /* canonical: one masked conditional subtract */
}

/* z = (x + y) mod p for canonical 0 <= x, y < p with no top-limb slack: the
 * self-add carry (possible only when 2^(64n) <= 2p) rides into the
 * conditional-subtract decision, and the modulus add-back is suppressed
 * whenever that carry was set. */
static void fp_add_canonical(uint64_t *z, const uint64_t *x, const uint64_t *y,
                             const uint64_t *p, int64_t n) {
    uint64_t carry = kp_fp_add_chain_u64(z, x, y, n);
    uint64_t borrow = kp_fp_sub_chain_u64(z, z, p, n);
    uint64_t mask = kp_fp_borrow_mask_u64(borrow & (carry ^ 1u));
    (void)kp_fp_add_masked_chain_u64(z, p, mask, n);
}

/* z = (x - y) mod p for canonical 0 <= x, y < p: one borrow, one masked
 * add-back; x == y maps to 0, never to p. */
static void fp_sub_canonical(uint64_t *z, const uint64_t *x, const uint64_t *y,
                             const uint64_t *p, int64_t n) {
    uint64_t borrow = kp_fp_sub_chain_u64(z, x, y, n);
    uint64_t mask = kp_fp_borrow_mask_u64(borrow);
    (void)kp_fp_add_masked_chain_u64(z, p, mask, n);
}

void CurvePointDoubleCompleteScalar(uint64_t *c, int64_t clen, const uint64_t *a, int64_t alen,
                                    const uint64_t *threeB, int64_t blen,
                                    const uint64_t *p, int64_t plen,
                                    uint64_t *scratch, int64_t slen, uint64_t p0inv) {
    int64_t n = clen < alen ? clen : alen;
    n = n / 3;
    if (blen < n) {
        n = blen;
    }
    if (plen < n) {
        n = plen;
    }
    if ((slen / 5) < n) {
        n = slen / 5;
    }
    if (n <= 0) {
        return;
    }
    uint64_t *t0 = scratch;
    uint64_t *t1 = scratch + n;
    uint64_t *t2 = scratch + 2 * n;
    uint64_t *wide = scratch + 3 * n;
    const uint64_t *x = a;
    const uint64_t *y = a + n;
    const uint64_t *z = a + 2 * n;
    uint64_t *x3 = c;
    uint64_t *y3 = c + n;
    uint64_t *z3 = c + 2 * n;

    fp_mul_canonical(t0, y, y, p, n, p0inv, wide);       /* t0 := Y^2 */
    kp_fp_moddouble_u64(z3, t0, p, n);                   /* Z3 := 2*t0 */
    kp_fp_moddouble_u64(z3, z3, p, n);                   /* Z3 := 4*t0 */
    kp_fp_moddouble_u64(z3, z3, p, n);                   /* Z3 := 8*t0 */
    fp_mul_canonical(t1, y, z, p, n, p0inv, wide);       /* t1 := Y*Z */
    fp_mul_canonical(t2, z, z, p, n, p0inv, wide);       /* t2 := Z^2 */
    fp_mul_canonical(t2, threeB, t2, p, n, p0inv, wide); /* t2 := 3b*Z^2 */
    fp_mul_canonical(x3, t2, z3, p, n, p0inv, wide);     /* X3 := t2*Z3 */
    fp_add_canonical(y3, t0, t2, p, n);                  /* Y3 := t0 + t2 */
    fp_mul_canonical(z3, t1, z3, p, n, p0inv, wide);     /* Z3 := t1*Z3, in-place over Z3 */
    fp_add_canonical(t1, t2, t2, p, n);                  /* t1 := 2*t2 (t1 is dead) */
    fp_add_canonical(t2, t1, t2, p, n);                  /* t2 := 3*t2 */
    fp_sub_canonical(t0, t0, t2, p, n);                  /* t0 := t0 - t2 */
    fp_mul_canonical(y3, t0, y3, p, n, p0inv, wide);     /* Y3 := t0*Y3, in-place over Y3 */
    fp_add_canonical(y3, x3, y3, p, n);                  /* Y3 := X3 + Y3, in-place */
    fp_mul_canonical(t1, x, y, p, n, p0inv, wide);       /* t1 := X*Y */
    fp_mul_canonical(x3, t0, t1, p, n, p0inv, wide);     /* X3 := t0*t1 */
    kp_fp_moddouble_u64(x3, x3, p, n);                   /* X3 := 2*X3, in-place */
}
