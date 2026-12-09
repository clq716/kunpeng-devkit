#include <stdint.h>

/* In-place int16 Barrett reduction, modulus parameterized, faithful to the
 * source asm idiom (truncating high multiply, no rounding compensation):
 * for i in [0, plen):  t = floor(v * m / 2^(16+k))  (signed, arithmetic
 * shift),  p[i] = (int16_t)(v - t*q).
 * Preconditions (violations leave p untouched, fail-safe): 0 < q <= 32767,
 * m in [-32768, 32767], k in [0, 15]. The triple (q, m, k) must satisfy
 * floor(v*m / 2^(16+k)) = floor(v/q) over the caller's value range; the
 * canonical lattice triple is (3329, 20159, 10). Result range: v >= 0 (the
 * typical post-multiply domain) always lands in [0, q); for negative v the
 * no-rounding floor form yields v mod q except that a negative multiple of
 * q maps to q itself, mirroring the mother asm exactly (do not add rounding
 * compensation here, it would diverge from the asm bit-for-bit). */
void kp_barrett_reduce_i16_scalar(int16_t *p, int64_t plen, int32_t q, int32_t m, int32_t k) {
    if (q <= 0 || q > 32767 || m < -32768 || m > 32767 || k < 0 || k > 15) {
        return;
    }
    const int32_t shift = 16 + k;
    for (int64_t i = 0; i < plen; i++) {
        int32_t v = p[i];
        int32_t t = (v * m) >> shift;
        p[i] = (int16_t)(v - t * q);
    }
}
