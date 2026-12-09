/*
 * poseidon2-kb16-permute: NEON kernel (armv8-a + Advanced SIMD).
 *
 * Same permutation contract as scalar.c (see the header there): Poseidon2,
 * KoalaBear prime p = 0x7f000001, width 16, n_full/n_partial rounds
 * (6/21 in the reference configuration). This file must stay bit-identical
 * to scalar.c; both consume canonical residues and both reduce modular
 * products with the same 64-bit widening multiply + remainder step.
 *
 * Instruction mapping of the vector source:
 *   - mod-p add : VADD / VSUB / VUMIN triple, mapped to vaddq_u32 +
 *                 vsubq_u32 + vminq_u32.
 *   - s-box x^3 : two modular multiplications per lane, widened with
 *                 vmull_u32 on the low and high 32-bit halves and reduced
 *                 with one scalar remainder per 64-bit product (documented
 *                 fallback: v8.0 Advanced SIMD has no 32x32 -> 64
 *                 remainder instruction, and the REDC-style fold in the
 *                 vector source needs Montgomery-form operands, which this
 *                 canonical contract does not use).
 *
 * The single-state contract limits NEON to per-lane uniform work (round
 * key add, s-box over all 16 lanes). The external matrix dots, the
 * internal diagonal M_I = J + diag16 application and the partial-round
 * lane-0 update are per-element reductions and stay scalar; the internal
 * matrix uses the same division-free parity-corrected halving identity
 * (x + p*(x&1)) / 2 as scalar.c for its 1/2^k entries.
 */
#include <stdint.h>
#include <arm_neon.h>

#define KP_KB_P UINT32_C(0x7f000001) /* 2^31 - 2^24 + 1 */

static inline uint32_t kp_kb_add(uint32_t a, uint32_t b)
{
    uint32_t s = a + b;
    if (s >= KP_KB_P)
        s -= KP_KB_P;
    return s;
}

static inline uint32_t kp_kb_sub(uint32_t a, uint32_t b)
{
    uint32_t d = a - b;
    if (a < b)
        d += KP_KB_P;
    return d;
}

static inline uint32_t kp_kb_mul(uint32_t a, uint32_t b)
{
    return (uint32_t)((uint64_t)a * (uint64_t)b % KP_KB_P);
}

static inline uint32_t kp_kb_halve(uint32_t x)
{
    return (x + ((x & UINT32_C(1)) ? KP_KB_P : UINT32_C(0))) >> 1;
}

static inline uint32_t kp_kb_sbox1(uint32_t x)
{
    return kp_kb_mul(kp_kb_mul(x, x), x);
}

/* VADD/VSUB/VUMIN mod-p add triple. Operands must be < p. */
/*
 * Fills m (row-major 16x16) with the standard width-16 external matrix,
 * circ(2*M4, M4, M4, M4): E[4b+c][4b'+c'] = M4[c][c'] scaled by 2 when
 * b == b' and by 1 otherwise. Same contract as the scalar.c generator;
 * bit-identical output.
 */

/* VADD/VSUB/VUMIN mod-p add triple. Operands must be < p. */
static inline uint32x4_t kp_kb_addq(uint32x4_t a, uint32x4_t b)
{
    uint32x4_t p = vdupq_n_u32(KP_KB_P);
    uint32x4_t t = vaddq_u32(a, b);
    uint32x4_t u = vsubq_u32(t, p);
    return vminq_u32(t, u);
}

/*
 * Vector modular multiply: UMULL-style widening into two 64-bit pairs with
 * vmull_u32, then one scalar 31-bit remainder per product. Bit-identical
 * to kp_kb_mul.
 */
static inline uint32x4_t kp_kb_mulq(uint32x4_t a, uint32x4_t b)
{
    uint64x2_t p01 = vmull_u32(vget_low_u32(a), vget_low_u32(b));
    uint64x2_t p23 = vmull_u32(vget_high_u32(a), vget_high_u32(b));
    uint64_t q[4];
    uint32_t r[4];
    vst1q_u64(q, p01);
    vst1q_u64(q + 2, p23);
    r[0] = (uint32_t)(q[0] % KP_KB_P);
    r[1] = (uint32_t)(q[1] % KP_KB_P);
    r[2] = (uint32_t)(q[2] % KP_KB_P);
    r[3] = (uint32_t)(q[3] % KP_KB_P);
    return vld1q_u32(r);
}

static const uint32_t kb_m4[4][4] = {
    { 2, 3, 1, 1 },
    { 1, 2, 3, 1 },
    { 1, 1, 2, 3 },
    { 3, 1, 1, 2 },
};

/* element (i,j) of circ(2*M4, M4, M4, M4) */
static uint32_t kb_ext_elem(int i, int j)
{
    return kb_m4[i % 4][j % 4] * ((i / 4) == (j / 4) ? 2u : 1u);
}

/* s <- ext_matrix * s mod p (closed form, no matrix storage); per-element dot. */
static void kb_ext_mds(uint32_t s[16])
{
    uint32_t t[16];
    int i, j;
    for (i = 0; i < 16; i++) {
        uint32_t acc = 0;
        for (j = 0; j < 16; j++)
            acc = kp_kb_add(acc, kp_kb_mul(kb_ext_elem(i, j), s[j]));
        t[i] = acc;
    }
    for (i = 0; i < 16; i++)
        s[i] = t[i];
}

/* out[i] = sum + diag16[i] * s[i]; division-free halving for 1/2^k. */
static void kb_internal_mds(uint32_t s[16])
{
    uint32_t sum = s[0];
    uint32_t t;
    int i, k;
    for (i = 1; i < 16; i++)
        sum = kp_kb_add(sum, s[i]);

    t = kp_kb_add(s[0], s[0]);
    s[0] = kp_kb_sub(sum, t);                  /* -2      */
    s[1] = kp_kb_add(sum, s[1]);               /* +1      */
    t = kp_kb_add(s[2], s[2]);
    s[2] = kp_kb_add(sum, t);                  /* +2      */
    s[3] = kp_kb_add(sum, kp_kb_halve(s[3]));  /* +1/2    */
    t = kp_kb_add(kp_kb_add(s[4], s[4]), s[4]);
    s[4] = kp_kb_add(sum, t);                  /* +3      */
    t = kp_kb_add(kp_kb_add(s[5], s[5]), kp_kb_add(s[5], s[5]));
    s[5] = kp_kb_add(sum, t);                  /* +4      */
    s[6] = kp_kb_sub(sum, kp_kb_halve(s[6]));  /* -1/2    */
    t = kp_kb_add(kp_kb_add(s[7], s[7]), s[7]);
    s[7] = kp_kb_sub(sum, t);                  /* -3      */
    t = kp_kb_add(kp_kb_add(s[8], s[8]), kp_kb_add(s[8], s[8]));
    s[8] = kp_kb_sub(sum, t);                  /* -4      */

    t = s[9];
    for (k = 0; k < 8; k++)
        t = kp_kb_halve(t);
    s[9] = kp_kb_add(sum, t);                  /* +1/2^8  */
    t = s[10];
    for (k = 0; k < 3; k++)
        t = kp_kb_halve(t);
    s[10] = kp_kb_add(sum, t);                 /* +1/8    */
    t = s[11];
    for (k = 0; k < 24; k++)
        t = kp_kb_halve(t);
    s[11] = kp_kb_add(sum, t);                 /* +1/2^24 */
    t = s[12];
    for (k = 0; k < 8; k++)
        t = kp_kb_halve(t);
    s[12] = kp_kb_sub(sum, t);                 /* -1/2^8  */
    t = s[13];
    for (k = 0; k < 3; k++)
        t = kp_kb_halve(t);
    s[13] = kp_kb_sub(sum, t);                 /* -1/8    */
    t = s[14];
    for (k = 0; k < 4; k++)
        t = kp_kb_halve(t);
    s[14] = kp_kb_sub(sum, t);                 /* -1/16   */
    t = s[15];
    for (k = 0; k < 24; k++)
        t = kp_kb_halve(t);
    s[15] = kp_kb_sub(sum, t);                 /* -1/2^24 */
}

void kp_poseidon2_kb16_permute_neon(uint32_t *state, int64_t state_len,
                                    const uint32_t *round_keys,
                                    int64_t round_keys_len,
                                    uint32_t *out, int64_t out_len)
{
    int32_t n_full = 6, n_partial = 21;
    int32_t rf = n_full / 2;
    int32_t r, j;
    const uint32_t *rk;

    if (state_len < 16 || out_len < 16 || round_keys_len < 27 * 16)
        return;

    kb_ext_mds(state);

    for (r = 0; r < rf; r++) {
        rk = round_keys + (int32_t)(r * 16);
        for (j = 0; j < 16; j += 4) {
            uint32x4_t x = kp_kb_addq(vld1q_u32(state + j),
                                      vld1q_u32(rk + j));
            uint32x4_t x2 = kp_kb_mulq(x, x);
            vst1q_u32(state + j, kp_kb_mulq(x2, x));
        }
        kb_ext_mds(state);
    }
    for (r = rf; r < rf + n_partial; r++) {
        rk = round_keys + (int32_t)(r * 16);
        state[0] = kp_kb_add(state[0], rk[0]);
        state[0] = kp_kb_sbox1(state[0]);
        kb_internal_mds(state);
    }
    for (r = rf + n_partial; r < n_full + n_partial; r++) {
        rk = round_keys + (int32_t)(r * 16);
        for (j = 0; j < 16; j += 4) {
            uint32x4_t x = kp_kb_addq(vld1q_u32(state + j),
                                      vld1q_u32(rk + j));
            uint32x4_t x2 = kp_kb_mulq(x, x);
            vst1q_u32(state + j, kp_kb_mulq(x2, x));
        }
        kb_ext_mds(state);
    }

    for (j = 0; j < 16; j++)
        out[j] = state[j];
}
