#include <stdint.h>

/* ML-DSA (FIPS 204) number-theoretic transform over a degree-n polynomial with
 * q = 8380417, forward and inverse, scalar C. The reference vector form runs
 * the same eight Cooley-Tukey / Gentleman-Sande stages in NEON quad-lane
 * butterflies; this tier is the behaviorally identical portable fallback and
 * needs only <stdint.h>.
 *
 * Representation, pinned to the reference:
 *   - Coefficients are field elements in [0, q), stored as int32_t. The caller
 *     passes the ring degree n (canonical 256, must be a power of two) and the
 *     Montgomery zeta table of n entries, zetas_mont[k] = zeta_k * R mod q
 *     with R = 2^32 mod q (R = 4193792 for the canonical q). Index 0 is
 *     unused; the transform consumes indices 1..n-1 in increasing order
 *     (forward) / decreasing order (inverse).
 *   - qminus_mont[k] = q - zetas_mont[k], the precomputed negated-Montgomery
 *     zeta table the inverse walks. Both tables use the same layout.
 *   - Every product is reduced with the Montgomery idiom of FIPS 204
 *     Algorithm 49: t = lo32(a*b) * qNegInv, result = (a*b + t*q) >> 32 with
 *     one conditional conditional-subtract of q. qNegInv = 4236238847 is
 *     -q^-1 mod 2^32. Intermediate values stay below 2q, so a single
 *     conditional correction restores the canonical [0, q) range.
 *
 * Stage structure (identical in forward and inverse reference):
 *   forward:  k = 1; for len = n/2 .. 1: for each group of 2*len coefficients:
 *             t = mulMont(zetas_mont[k], f[i+len]);
 *             f[i+len] = subMod(f[i], t); f[i] = addMod(f[i], t); k++.
 *   inverse:  k = n-1; for len = 1 .. n/2:
 *             t = f[i]; f[i] = addMod(t, f[i+len]);
 *             f[i+len] = mulSubMont(qminus_mont[k], t, f[i+len]); k--.
 *   then:     f[i] = mulMont(f[i], 41978), the inverse-degree scale
 *             41978 = (256^-1 mod q) * (2^32)^2 mod q for n = 256, which
 *             keeps the output in the Montgomery domain: feeding the forward
 *             output returns the original coefficients scaled by R mod q.
 * Generalizing to other degrees requires recomputing that scale as
 * (n^-1 mod q) * (2^32)^2 mod q.
 */

#define KP_MLDSA_Q         8380417u
#define KP_MLDSA_QNEGINV   4236238847u
#define KP_MLDSA_INV256MONT 41978u

/* Montgomery reduction of the 64-bit product p = a*b with a, b in [0, q). */
static int32_t kp_mldsa_mul_mont(int32_t a, int32_t b)
{
	uint64_t p = (uint64_t)(uint32_t)a * (uint32_t)b;
	uint32_t t = (uint32_t)p * KP_MLDSA_QNEGINV;
	uint32_t m = (uint32_t)((p + (uint64_t)t * KP_MLDSA_Q) >> 32);
	uint32_t x = m - KP_MLDSA_Q;

	/* m < 2q, so one conditional add-back of q restores [0, q). */
	x += (x >> 31) * KP_MLDSA_Q;
	return (int32_t)x;
}

/* Montgomery product of two Montgomery-domain values, used for the final
 * inverse-degree scaling; same arithmetic as kp_mldsa_mul_mont. */
static int32_t kp_mldsa_mul_mont_u(int32_t a, uint32_t b)
{
	uint64_t p = (uint64_t)(uint32_t)a * b;
	uint32_t t = (uint32_t)p * KP_MLDSA_QNEGINV;
	uint32_t m = (uint32_t)((p + (uint64_t)t * KP_MLDSA_Q) >> 32);
	uint32_t x = m - KP_MLDSA_Q;

	x += (x >> 31) * KP_MLDSA_Q;
	return (int32_t)x;
}

static int32_t kp_mldsa_add_mod(int32_t a, int32_t b)
{
	uint32_t x = (uint32_t)a + (uint32_t)b;

	x -= KP_MLDSA_Q;
	x += (x >> 31) * KP_MLDSA_Q;
	return (int32_t)x;
}

static int32_t kp_mldsa_sub_mod(int32_t a, int32_t b)
{
	uint32_t x = (uint32_t)a - (uint32_t)b + KP_MLDSA_Q;

	x -= KP_MLDSA_Q;
	x += (x >> 31) * KP_MLDSA_Q;
	return (int32_t)x;
}

/* a * (b - c) in the Montgomery domain: the inverse butterfly fuses the
 * subtraction with the product to skip one range reduction, matching the
 * reference mulSub (a * (b - c + q) folded into the 64-bit product). */
static int32_t kp_mldsa_mul_sub_mont(int32_t a, int32_t b, int32_t c)
{
	uint64_t p = (uint64_t)(uint32_t)a * ((uint32_t)b - (uint32_t)c + KP_MLDSA_Q);
	uint32_t t = (uint32_t)p * KP_MLDSA_QNEGINV;
	uint32_t m = (uint32_t)((p + (uint64_t)t * KP_MLDSA_Q) >> 32);
	uint32_t x = m - KP_MLDSA_Q;

	x += (x >> 31) * KP_MLDSA_Q;
	return (int32_t)x;
}

/* Reject degrees the transform cannot process: null buffers, degree below 2
 * (degree 0 and 1 are no-ops by definition), and non-power-of-two degrees. */
static int kp_mldsa_ntt_shape_ok(int64_t n)
{
	return n >= 2 && (n & (n - 1)) == 0;
}

void kp_mldsa_ntt_base_fwd_scalar(int32_t *f, int64_t f_len, const int32_t *zetas_mont,
                                  int64_t zetas_len)
{
    int64_t n = f_len;
    (void)zetas_len;
	int64_t len, start, j, k;

	if (f == 0 || zetas_mont == 0 || !kp_mldsa_ntt_shape_ok(n))
		return;

	k = 1;
	for (len = n / 2; len >= 1; len /= 2) {
		for (start = 0; start < n; start += 2 * len) {
			int32_t zeta = zetas_mont[k++];

			for (j = start; j < start + len; j++) {
				int32_t t = kp_mldsa_mul_mont(zeta, f[j + len]);

				f[j + len] = kp_mldsa_sub_mod(f[j], t);
				f[j] = kp_mldsa_add_mod(f[j], t);
			}
		}
	}
}

static void kp_mldsa_ntt_base_inv(int32_t *f, int64_t n, const int32_t *zetas_mont,
				  const int32_t *qminus_mont)
{
	int64_t len, start, j, k, i;

	(void)zetas_mont; /* the inverse walks the negated table only */

	if (f == 0 || qminus_mont == 0 || !kp_mldsa_ntt_shape_ok(n))
		return;

	k = n - 1;
	for (len = 1; len < n; len *= 2) {
		for (start = 0; start < n; start += 2 * len) {
			int32_t zeta = qminus_mont[k--];

			for (j = start; j < start + len; j++) {
				int32_t t = f[j];

				f[j] = kp_mldsa_add_mod(t, f[j + len]);
				f[j + len] = kp_mldsa_mul_sub_mont(zeta, t, f[j + len]);
			}
		}
	}

	for (i = 0; i < n; i++)
		f[i] = kp_mldsa_mul_mont_u(f[i], KP_MLDSA_INV256MONT);
}
