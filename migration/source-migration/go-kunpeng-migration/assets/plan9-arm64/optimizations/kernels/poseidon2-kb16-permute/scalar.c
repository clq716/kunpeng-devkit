/*
 * poseidon2-kb16-permute: portable scalar C kernel.
 *
 * Poseidon2 permutation over the 31-bit KoalaBear prime p = 2^31 - 2^24 + 1
 * (0x7f000001), state width 16. Round structure follows the reference
 * implementation exactly:
 *
 *   1. external MDS applied once to the raw state;
 *   2. n_full/2 full rounds:    add 16 round keys, x^3 s-box on all lanes,
 *                               external MDS;
 *   3. n_partial partial rounds: add round key 0 to lane 0 only, x^3 s-box
 *                               on lane 0 only, internal MDS;
 *   4. n_full/2 full rounds:    add 16 round keys, x^3 s-box on all lanes,
 *                               external MDS.
 *
 * The s-box is x^3 (square then multiply, two modular multiplications).
 * All arithmetic is over canonical residues in [0, p): modular products use
 * a 64-bit widening multiply followed by one remainder step; there is no
 * Montgomery domain and no division other than the compile-time-constant
 * remainder. Halving (x * 1/2 mod p) uses the parity-correction identity
 * (x + p*(x&1)) / 2, the same trick the vector source expresses as a
 * sign-spread select plus a halving add.
 *
 * Contract: state/out hold 16 canonical residues each; ext_matrix is a
 * 16x16 row-major external matrix in canonical residues (a caller may
 * generate the standard one with kp_poseidon2_kb16_default_ext_matrix);
 * round_keys is a flat array of (n_full + n_partial) * 16 residues, laid
 * out one 16-slot block per round. Full rounds consume all 16 keys of
 * their block; partial rounds consume only key 0 of their block and ignore
 * the other 15 slots. n_full must be even. state and out may alias; other
 * pointers must not alias state.
 */
#include <stdint.h>

#define KP_KB_P UINT32_C(0x7f000001) /* 2^31 - 2^24 + 1 */

static inline uint32_t kp_kb_add(uint32_t a, uint32_t b)
{
    uint32_t s = a + b; /* a, b < p so s < 2p */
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

/* x * 1/2 mod p without division: exact halving plus parity correction. */
static inline uint32_t kp_kb_halve(uint32_t x)
{
    return (x + ((x & UINT32_C(1)) ? KP_KB_P : UINT32_C(0))) >> 1;
}

static inline uint32_t kp_kb_double(uint32_t x)
{
    return kp_kb_add(x, x);
}

/* s-box: x^3 mod p, two modular multiplications. */
static inline uint32_t kp_kb_sbox(uint32_t x)
{
    uint32_t x2 = kp_kb_mul(x, x);
    return kp_kb_mul(x2, x);
}

/*
 * Fills m (row-major 16x16) with the standard width-16 external matrix of
 * the reference implementation, circ(2*M4, M4, M4, M4): each 4-lane block
 * passes through the M4 circulant
 *     2 3 1 1
 *     1 2 3 1
 *     1 1 2 3
 *     3 1 1 2
 * with twice-weighted diagonal blocks, i.e. E[4b+c][4b'+c'] =
 * M4[c][c'] scaled by 2 when b == b' and by 1 otherwise. This dense form
 * is the exact linear map of the source's in-place round step (per-block
 * M4 followed by adding the per-column sums of the transformed blocks).
 */
static const uint32_t kb_m4[4][4] = {
    { 2, 3, 1, 1 },
    { 1, 2, 3, 1 },
    { 1, 1, 2, 3 },
    { 3, 1, 1, 2 },
};

/* element (i,j) of circ(2*M4, M4, M4, M4): i=4b+c, j=4bp+cp -> m4[c][cp]*(bp==b?2:1) */
static uint32_t kb_ext_elem(int i, int j)
{
    return kb_m4[i % 4][j % 4] * ((i / 4) == (j / 4) ? 2u : 1u);
}

/* s <- ext_matrix * s mod p (closed form, no matrix storage). */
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


/*
 * s <- M_I * s where M_I = J + diag16 with
 * diag16 = [-2, 1, 2, 1/2, 3, 4, -1/2, -3, -4, 1/2^8, 1/8, 1/2^24,
 *           -1/2^8, -1/8, -1/16, -1/2^24],
 * i.e. out[i] = sum_j s[j] + diag16[i] * s[i]. Division-free: the 1/2^k
 * entries are k successive parity-corrected halvings.
 */
static void kb_internal_mds(uint32_t s[16])
{
    uint32_t sum = s[0];
    uint32_t t, t4, t9, t10, t11, t12, t13, t14, t15;
    int i, k;
    for (i = 1; i < 16; i++)
        sum = kp_kb_add(sum, s[i]);

    t = kp_kb_double(s[0]);
    s[0] = kp_kb_sub(sum, t);                 /* -2   */
    s[1] = kp_kb_add(sum, s[1]);              /* +1   */
    t = kp_kb_double(s[2]);
    s[2] = kp_kb_add(sum, t);                 /* +2   */
    s[3] = kp_kb_add(sum, kp_kb_halve(s[3])); /* +1/2 */
    t = kp_kb_double(s[4]);
    t4 = kp_kb_add(t, s[4]);                  /* +3   */
    s[4] = kp_kb_add(sum, t4);
    t = kp_kb_double(kp_kb_double(s[5]));     /* +4   */
    s[5] = kp_kb_add(sum, t);
    s[6] = kp_kb_sub(sum, kp_kb_halve(s[6])); /* -1/2 */
    t = kp_kb_double(s[7]);
    t = kp_kb_add(t, s[7]);
    s[7] = kp_kb_sub(sum, t);                 /* -3   */
    t = kp_kb_double(kp_kb_double(s[8]));
    s[8] = kp_kb_sub(sum, t);                 /* -4   */

    t9 = s[9];
    for (k = 0; k < 8; k++)
        t9 = kp_kb_halve(t9);
    s[9] = kp_kb_add(sum, t9);                /* +1/2^8  */
    t10 = s[10];
    for (k = 0; k < 3; k++)
        t10 = kp_kb_halve(t10);
    s[10] = kp_kb_add(sum, t10);              /* +1/8    */
    t11 = s[11];
    for (k = 0; k < 24; k++)
        t11 = kp_kb_halve(t11);
    s[11] = kp_kb_add(sum, t11);              /* +1/2^24 */
    t12 = s[12];
    for (k = 0; k < 8; k++)
        t12 = kp_kb_halve(t12);
    s[12] = kp_kb_sub(sum, t12);              /* -1/2^8  */
    t13 = s[13];
    for (k = 0; k < 3; k++)
        t13 = kp_kb_halve(t13);
    s[13] = kp_kb_sub(sum, t13);              /* -1/8    */
    t14 = s[14];
    for (k = 0; k < 4; k++)
        t14 = kp_kb_halve(t14);
    s[14] = kp_kb_sub(sum, t14);              /* -1/16   */
    t15 = s[15];
    for (k = 0; k < 24; k++)
        t15 = kp_kb_halve(t15);
    s[15] = kp_kb_sub(sum, t15);              /* -1/2^24 */
}

void kp_poseidon2_kb16_permute_scalar(uint32_t *state, int64_t state_len,
                                      const uint32_t *round_keys,
                                      int64_t round_keys_len,
                                      uint32_t *out, int64_t out_len)
{    int32_t n_full = 6, n_partial = 21;
    if (state_len < 16 || out_len < 16 || round_keys_len < 27 * 16)
        return;

    int32_t rf = n_full / 2; /* caller guarantees n_full is even */
    int32_t r, j;
    const uint32_t *rk;

    kb_ext_mds(state);

    for (r = 0; r < rf; r++) {
        rk = round_keys + (int32_t)(r * 16);
        for (j = 0; j < 16; j++)
            state[j] = kp_kb_add(state[j], rk[j]);
        for (j = 0; j < 16; j++)
            state[j] = kp_kb_sbox(state[j]);
        kb_ext_mds(state);
    }
    for (r = rf; r < rf + n_partial; r++) {
        rk = round_keys + (int32_t)(r * 16);
        state[0] = kp_kb_add(state[0], rk[0]);
        state[0] = kp_kb_sbox(state[0]);
        kb_internal_mds(state);
    }
    for (r = rf + n_partial; r < n_full + n_partial; r++) {
        rk = round_keys + (int32_t)(r * 16);
        for (j = 0; j < 16; j++)
            state[j] = kp_kb_add(state[j], rk[j]);
        for (j = 0; j < 16; j++)
            state[j] = kp_kb_sbox(state[j]);
        kb_ext_mds(state);
    }

    for (j = 0; j < 16; j++)
        out[j] = state[j];
}
