/*
 * ML-DSA (FIPS 204) NTT-domain pointwise Montgomery multiply kernels,
 * portable scalar tier.
 *
 * Source arm64 asm signature (BaseNEON twins, FEAT_RDM-free form), note
 * the Go/asm argument order places the destination last:
 *   func nttMulBaseNEON(lhs, rhs, out *nttElement)
 *   func nttMulAccBaseNEON(lhs, rhs, out *nttElement)   out is the accumulator
 *   func nttMatRowVecMulBaseNEON(dst, vec, matRow *nttElement, len int)
 * The C entries below keep the destination first; callers re-flowing the
 * asm must swap the pointer arguments accordingly.
 *
 * Domain conventions pinned from the pure-Go reference:
 *   q       = 8380417
 *   R       = 2^32, r = R mod q = 4193792
 *   qNegInv = 4236238847 (-q^-1 mod 2^32)
 * fieldMul(a, b) is the Montgomery multiply: t = low32(a*b) * qNegInv
 * (uint32 wraparound), v = (a*b + t*q) >> 32, then one conditional
 * subtract of q. Unlike ML-KEM, the ML-DSA NTT covers the full 256-dim
 * ring, so the pointwise multiply is lane-independent: no gamma table,
 * no degree-2 pairing, no zeta table for these kernels.
 *
 * nttMul:   out[i] = fieldMul(lhs[i], rhs[i])              (replace)
 * nttMulAcc: out[i] = fieldAdd(out[i], fieldMul(lhs[i], rhs[i]))
 *           out is the accumulator; entries must be reduced in [0, q)
 *           before the call so the single conditional subtract holds.
 * nttMatRowVecMul: for every coefficient position i of the 256-coefficient
 *           element,
 *             acc = fieldMul(vec[0][i], matRow[0][i])
 *             acc = fieldAdd(acc, fieldMul(vec[j][i], matRow[j][i]))  j=1..len-1
 *             dst[i] = acc
 * vec and matRow are arrays of len consecutive 256-coefficient elements
 * (element stride 1024 bytes); the dot product runs across polynomials
 * per coefficient position. dst is ASSIGNED, not accumulated: it is fully
 * overwritten with the dot-product result, exactly like the pure-Go
 * reference. Canonical len values come from the ML-DSA parameter sets
 * (4, 5 and 7); n = 0 is a caller error in Go (index panic) and a no-op
 * here.
 */

#include <stddef.h>
#include <stdint.h>

#define KP_MLDSA_Q        8380417u
#define KP_MLDSA_QNEGINV  4236238847u
#define KP_MLDSA_ELEM_N   256

/* fieldReduceOnce: input < 2q, output in [0, q). */
static int32_t kp_mldsa_reduce_once(uint32_t v)
{
	if (v >= KP_MLDSA_Q)
		v -= KP_MLDSA_Q;
	return (int32_t)v;
}

/* fieldMul: Montgomery multiply, R = 2^32. Result in [0, q). */
static int32_t kp_mldsa_mul_mont(int32_t a, int32_t b)
{
	uint64_t p = (uint64_t)(uint32_t)a * (uint32_t)b;
	uint32_t t = (uint32_t)p * KP_MLDSA_QNEGINV;
	uint32_t v = (uint32_t)((p + (uint64_t)t * KP_MLDSA_Q) >> 32);

	return kp_mldsa_reduce_once(v);
}

/*
 * out[i] = Montgomery multiply of lhs[i] and rhs[i], lane-independent.
 * Canonical n = 256 coefficients per nttElement; the kernel stays generic
 * over n. Negative n is a no-op. out must not alias lhs or rhs.
 */
void kp_mldsa_ntt_mul_base_scalar(const int32_t *lhs, int64_t lhs_len,
				  const int32_t *rhs, int64_t rhs_len,
				  int32_t *out, int64_t out_len)
{
	int64_t n = lhs_len < rhs_len ? lhs_len : rhs_len;

	if (n > out_len)
		n = out_len;
	int64_t i;

	if (out == NULL || lhs == NULL || rhs == NULL || n < 0)
		return;
	for (i = 0; i < n; i++)
		out[i] = kp_mldsa_mul_mont(lhs[i], rhs[i]);
}

/*
 * out[i] += Montgomery multiply of lhs[i] and rhs[i], lane-independent,
 * one conditional subtract per update. Canonical n = 256; negative n is a
 * no-op. out entries must be reduced in [0, q) before the call so the
 * accumulated value stays below 2q. The Go asm signature is
 * nttMulAccBaseNEON(lhs, rhs, out) with the accumulator last.
 */
static void kp_mldsa_ntt_mulacc_base(int32_t *out, const int32_t *lhs,
				     const int32_t *rhs, int64_t n)
{
	int64_t i;

	if (out == NULL || lhs == NULL || rhs == NULL || n < 0)
		return;
	for (i = 0; i < n; i++)
		out[i] = kp_mldsa_reduce_once((uint32_t)out[i] +
					      (uint32_t)kp_mldsa_mul_mont(lhs[i],
									  rhs[i]));
}

/*
 * Row-of-matrix times vector dot product in the NTT domain: for each of
 * the 256 coefficient positions, dst[i] is the len-term dot product of
 * vec[j][i] and matRow[j][i], each product a Montgomery multiply and each
 * partial sum reduced once. dst is overwritten (not accumulated), and
 * each coefficient is written exactly once, so dst may not alias vec or
 * matRow. n is the row length in whole 256-coefficient elements
 * (canonical parameter-set values 4, 5 and 7); n <= 0 is a no-op here
 * while the Go reference panics on the empty first access.
 */
static void kp_mldsa_ntt_matrowvec_base(int32_t *dst, const int32_t *vec,
					const int32_t *matRow, int64_t n)
{
	int64_t i, j;

	if (dst == NULL || vec == NULL || matRow == NULL || n <= 0)
		return;
	for (i = 0; i < KP_MLDSA_ELEM_N; i++) {
		int32_t acc = kp_mldsa_mul_mont(vec[i], matRow[i]);

		for (j = 1; j < n; j++) {
			int64_t off = j * KP_MLDSA_ELEM_N;

			acc = kp_mldsa_reduce_once(
				(uint32_t)acc +
				(uint32_t)kp_mldsa_mul_mont(vec[off + i],
							    matRow[off + i]));
		}
		dst[i] = acc;
	}
}
