/*
 * ML-KEM (FIPS 203) NTT-domain pointwise Montgomery multiply kernels,
 * portable scalar tier.
 *
 * Source arm64 asm signature (BaseNEON twins, FEAT_RDM-free form):
 *   func internalNTTMulBaseNEON(out, lhs, rhs *nttElement)
 *   func internalNTTMulAccBaseNEON(acc, lhs, rhs *nttElement)
 *   func internalNTTMulAccKeyGenBaseNEON(acc, lhs, rhs *nttElement)
 * The C entries below keep the destination first; the asm places acc/out
 * first as well (Go pointer args in that order).
 *
 * Domain conventions pinned from the pure-Go Montgomery reference:
 *   q        = 3329
 *   R        = 2^16, r  = R mod q = 2285
 *   qNegInv  = 3327 (-q^-1 mod 2^16)
 *   rr       = 1353 (R^2 mod q)
 *   gammasMontgomery[i] = gammas[i] * R mod q (128 entries, degree-2
 *   pairing constants for the FIPS 203 zeta pairing)
 * Values are Montgomery representatives scaled by R^-1 where noted below.
 *
 * Pointwise multiply (one degree-2 pair, FIPS 203 zeta pairing):
 *   even = MontMul(a0,b0) + MontMul(MontMul(a1,b1), gammaMont[i/2])
 *   odd  = MontMul(a0,b1) + MontMul(a1,b0)
 * Each summand is a Montgomery representative (one factor R^-1), so the
 * pair result "delta" is the Montgomery rep of the true product.
 *
 * internalNTTMulAcc: acc[i] = fieldAdd(acc[i], delta[i]); acc stays in the
 * Montgomery domain, matching the encrypt/decrypt accumulators whose
 * inverse NTT compensates the R^-1 factor.
 *
 * internalNTTMulAccKeyGen: identical delta, but converted from the
 * Montgomery domain to the standard domain before accumulating:
 *   MontMul(delta, rr) = delta * R^2 * R^-1 = delta * R^-1 * R^0
 * because delta already carries exactly one R^-1. The keygen accumulator
 * starts from the error polynomial e, whose NTT-domain values live in the
 * standard domain, so every accumulated delta must be converted; the
 * result is byte-encoded as the public key directly.
 *
 * Canonical n = 256 (nttElement holds 256 coefficients; the kernels stay
 * generic over the n parameter and process floor(n/2) degree-2 pairs, so
 * n must be even). All buffers hold int32 coefficients in [0, q); acc/out
 * entries are assumed reduced in [0, q) before the call. Kernel outputs
 * are fully reduced into [0, q). Aliasing: the asm reads lhs/rhs fully
 * before writing acc/out per 8-lane chunk, and these scalar kernels read
 * each pair before writing it, so acc/out may alias neither lhs nor rhs
 * except in the trivial whole-buffer overlap-free case; callers keep the
 * Go convention of distinct nttElement values.
 */

#include <stddef.h>
#include <stdint.h>

#define KP_MLKEM_Q       3329
#define KP_MLKEM_QNEGINV 3327u
#define KP_MLKEM_RR      1353u

/* gammas[i] * 2^16 mod 3329, i = 0..127 (FIPS 203 zeta pairing constants). */
static const int32_t kp_mlkem_gammas_montgomery[128] = {
	2226, 1103, 430, 2899, 555, 2774, 843, 2486,
	2078, 1251, 871, 2458, 1550, 1779, 105, 3224,
	422, 2907, 587, 2742, 177, 3152, 3094, 235,
	3038, 291, 2869, 460, 1574, 1755, 1653, 1676,
	3083, 246, 778, 2551, 1159, 2170, 3182, 147,
	2552, 777, 1483, 1846, 2727, 602, 1119, 2210,
	1739, 1590, 644, 2685, 2457, 872, 349, 2980,
	418, 2911, 329, 3000, 3173, 156, 3254, 75,
	817, 2512, 1097, 2232, 603, 2726, 610, 2719,
	1322, 2007, 2044, 1285, 1864, 1465, 384, 2945,
	2114, 1215, 3193, 136, 1218, 2111, 1994, 1335,
	2455, 874, 220, 3109, 2142, 1187, 1670, 1659,
	2144, 1185, 1799, 1530, 2051, 1278, 794, 2535,
	1819, 1510, 2475, 854, 2459, 870, 478, 2851,
	3221, 108, 3021, 308, 996, 2333, 991, 2338,
	958, 2371, 1869, 1460, 1522, 1807, 1628, 1701
};

/* fieldReduceOnce: input < 2q, output in [0, q). */
static int32_t kp_mlkem_reduce_once(uint32_t v)
{
	if (v >= (uint32_t)KP_MLKEM_Q)
		v -= (uint32_t)KP_MLKEM_Q;
	return (int32_t)v;
}

/* fieldMontMul: Montgomery multiply, R = 2^16. Result in [0, q). */
static int32_t kp_mlkem_mul_mont(int32_t a, int32_t b)
{
	uint32_t p = (uint32_t)(uint32_t)a * (uint32_t)b;
	uint32_t t = (uint16_t)((uint16_t)p * (uint16_t)KP_MLKEM_QNEGINV);
	uint32_t v = (p + t * (uint32_t)KP_MLKEM_Q) >> 16;

	return kp_mlkem_reduce_once(v);
}

/*
 * One degree-2 pair: (a0 + a1*x)(b0 + b1*x) mod (x^2 - zeta), with the
 * zeta pairing carried by gammas_montgomery[pair]. delta = Montgomery rep
 * of the pair product, fully reduced into [0, q) like the asm does with
 * its CMGT/VSUB conditional subtract before the acc update.
 */
static void kp_mlkem_mul_pair(int32_t a0, int32_t a1, int32_t b0, int32_t b1,
			      int32_t gamma_mont, int32_t *even, int32_t *odd)
{
	int32_t e = kp_mlkem_reduce_once((uint32_t)kp_mlkem_mul_mont(a0, b0) +
					 (uint32_t)kp_mlkem_mul_mont(
						 kp_mlkem_mul_mont(a1, b1),
						 gamma_mont));
	int32_t o = kp_mlkem_reduce_once((uint32_t)kp_mlkem_mul_mont(a0, b1) +
					 (uint32_t)kp_mlkem_mul_mont(a1, b0));

	*even = e;
	*odd = o;
}

/*
 * acc[i] += lhs[i] * rhs[i] over degree-2 pairs, all in the Montgomery
 * domain. Canonical n = 256 (128 pairs). n must be even; a negative n is
 * a no-op. acc entries must be reduced in [0, q) before the call.
 */
void kp_mlkem_ntt_mulacc_base_scalar(int32_t *acc, int64_t acc_len, const int32_t *lhs,
				     int64_t lhs_len, const int32_t *rhs, int64_t rhs_len)
{
	int64_t i;
	int64_t n = acc_len < lhs_len ? acc_len : lhs_len;

	if (n > rhs_len)
		n = rhs_len;
	if (acc == NULL || lhs == NULL || rhs == NULL || n < 2)
		return;
	for (i = 0; i + 1 < n; i += 2) {
		int32_t e, o;

		kp_mlkem_mul_pair(lhs[i], lhs[i + 1], rhs[i], rhs[i + 1],
				  kp_mlkem_gammas_montgomery[i >> 1], &e, &o);
		acc[i] = kp_mlkem_reduce_once((uint32_t)acc[i] + (uint32_t)e);
		acc[i + 1] = kp_mlkem_reduce_once((uint32_t)acc[i + 1] +
						  (uint32_t)o);
	}
}

/*
 * out[i] = lhs[i] * rhs[i] over degree-2 pairs, out-of-place. Canonical
 * n = 256. n must be even; a negative n is a no-op. out must not alias
 * lhs or rhs.
 */
static void kp_mlkem_ntt_mul_base(int32_t *out, const int32_t *lhs,
				  const int32_t *rhs, int64_t n)
{
	int64_t i;

	if (out == NULL || lhs == NULL || rhs == NULL || n < 2)
		return;
	for (i = 0; i + 1 < n; i += 2) {
		int32_t e, o;

		kp_mlkem_mul_pair(lhs[i], lhs[i + 1], rhs[i], rhs[i + 1],
				  kp_mlkem_gammas_montgomery[i >> 1], &e, &o);
		out[i] = e;
		out[i + 1] = o;
	}
}

/*
 * Keygen variant of the accumulate kernel: same delta as the plain
 * multiply, but each delta is converted from the Montgomery domain to the
 * standard domain via MontMul(delta, rr = R^2 mod q = 1353) before it is
 * added into acc. This matches internalNTTMulAccKeyGenBaseNEON, whose
 * accumulator holds standard-domain NTT values (the error polynomial).
 * Canonical n = 256; n must be even; a negative n is a no-op.
 */
static void kp_mlkem_ntt_mulacckg_base(int32_t *acc, const int32_t *lhs,
				       const int32_t *rhs, int64_t n)
{
	int64_t i;

	if (acc == NULL || lhs == NULL || rhs == NULL || n < 2)
		return;
	for (i = 0; i + 1 < n; i += 2) {
		int32_t e, o, es, os;

		kp_mlkem_mul_pair(lhs[i], lhs[i + 1], rhs[i], rhs[i + 1],
				  kp_mlkem_gammas_montgomery[i >> 1], &e, &o);
		es = kp_mlkem_mul_mont(e, (int32_t)KP_MLKEM_RR);
		os = kp_mlkem_mul_mont(o, (int32_t)KP_MLKEM_RR);
		acc[i] = kp_mlkem_reduce_once((uint32_t)acc[i] + (uint32_t)es);
		acc[i + 1] = kp_mlkem_reduce_once((uint32_t)acc[i + 1] +
						  (uint32_t)os);
	}
}
