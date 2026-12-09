/* sm3-block-compress scalar-only kernel.
 * SM3 message block compression (GB/T 32905-2016), one 64-byte block at a time.
 * Semantics of the pure-Go reference (gmsm internal/sm3 blockGeneric):
 *   h  : 8 uint32 chaining values, compressed in place: after every block the
 *        round state is XORed into h, like the source. With no whole block
 *        h is left untouched and the return value is 0.
 *   p  : message bytes, processed only as whole 64-byte blocks.
 *   n  : byte length of p; bytes beyond floor(n/64)*64 are ignored.
 *   t  : optional per-round constants table, 64 uint32 entries, used in the
 *        pre-rotated form exactly like the source _K table (t[j] is added
 *        directly inside SS1). t == NULL selects the standard table
 *        K[j] = rotl(T0, j) for j < 16, rotl(T1, j) for j >= 16 with
 *        T0 = 0x79cc4519 and T1 = 0x7a879d8a.
 *   returns the number of bytes actually compressed (whole blocks * 64).
 * Block words are BIG-endian per the SM3 spec; do not switch to little-endian.
 * Self-contained: only stdint.h, no atoms headers. */
#include <stdint.h>

static inline uint32_t kp_sm3_rotl32(uint32_t x, unsigned r)
{
    if (r == 0 || r >= 32u) {
        return x;
    }
    return (x << r) | (x >> (32u - r));
}

static inline uint32_t kp_sm3_load_be32(const uint8_t *p)
{
    return ((uint32_t)p[0] << 24) | ((uint32_t)p[1] << 16) |
           ((uint32_t)p[2] << 8) | (uint32_t)p[3];
}

#define KP_SM3_T_LOWER UINT32_C(0x79cc4519) /* Tj for j < 16 */
#define KP_SM3_T_UPPER UINT32_C(0x7a879d8a) /* Tj for j >= 16 */

/* Standard per-round constants in pre-rotated form, same layout as the
 * source _K table: K[j] = rotl(Tj, j mod 32). */
static const uint32_t kp_sm3_k[64] = {
    0x79cc4519u, 0xf3988a32u, 0xe7311465u, 0xce6228cbu,
    0x9cc45197u, 0x3988a32fu, 0x7311465eu, 0xe6228cbcu,
    0xcc451979u, 0x988a32f3u, 0x311465e7u, 0x6228cbceu,
    0xc451979cu, 0x88a32f39u, 0x11465e73u, 0x228cbce6u,
    0x9d8a7a87u, 0x3b14f50fu, 0x7629ea1eu, 0xec53d43cu,
    0xd8a7a879u, 0xb14f50f3u, 0x629ea1e7u, 0xc53d43ceu,
    0x8a7a879du, 0x14f50f3bu, 0x29ea1e76u, 0x53d43cecu,
    0xa7a879d8u, 0x4f50f3b1u, 0x9ea1e762u, 0x3d43cec5u,
    0x7a879d8au, 0xf50f3b14u, 0xea1e7629u, 0xd43cec53u,
    0xa879d8a7u, 0x50f3b14fu, 0xa1e7629eu, 0x43cec53du,
    0x879d8a7au, 0x0f3b14f5u, 0x1e7629eau, 0x3cec53d4u,
    0x79d8a7a8u, 0xf3b14f50u, 0xe7629ea1u, 0xcec53d43u,
    0x9d8a7a87u, 0x3b14f50fu, 0x7629ea1eu, 0xec53d43cu,
    0xd8a7a879u, 0xb14f50f3u, 0x629ea1e7u, 0xc53d43ceu,
    0x8a7a879du, 0x14f50f3bu, 0x29ea1e76u, 0x53d43cecu,
    0xa7a879d8u, 0x4f50f3b1u, 0x9ea1e762u, 0x3d43cec5u
};

/* P1 message-expansion permutation: x ^ rotl(x,15) ^ rotl(x,23). */
static inline uint32_t kp_sm3_p1(uint32_t x)
{
    return x ^ kp_sm3_rotl32(x, 15) ^ kp_sm3_rotl32(x, 23);
}

static void kp_sm3_compress_one(uint32_t *h, const uint8_t *p, const uint32_t *t)
{
    uint32_t w[68];
    uint32_t a, b, c, d, e, f, g, hh;
    unsigned j;

    /* first 16 words, big-endian */
    for (j = 0; j < 16; j++) {
        w[j] = kp_sm3_load_be32(p + 4u * j);
    }
    /* expansion: W[j] = P1(W[j-16] ^ W[j-9] ^ rotl(W[j-3],15))
     *                     ^ rotl(W[j-13],7) ^ W[j-6] */
    for (j = 16; j < 68; j++) {
        w[j] = kp_sm3_p1(w[j - 16] ^ w[j - 9] ^ kp_sm3_rotl32(w[j - 3], 15)) ^
               kp_sm3_rotl32(w[j - 13], 7) ^ w[j - 6];
    }

    a = h[0]; b = h[1]; c = h[2]; d = h[3];
    e = h[4]; f = h[5]; g = h[6]; hh = h[7];

    /* rounds 0..15: FFj/GGj are plain XOR, Tj = T_LOWER */
    for (j = 0; j < 16; j++) {
        uint32_t t_j = (t != 0) ? t[j] : kp_sm3_k[j];
        uint32_t a12 = kp_sm3_rotl32(a, 12);
        uint32_t ss1 = kp_sm3_rotl32(a12 + e + t_j, 7);
        uint32_t ss2 = ss1 ^ a12;
        uint32_t tt1 = (a ^ b ^ c) + d + ss2 + (w[j] ^ w[j + 4]);
        uint32_t tt2 = (e ^ f ^ g) + hh + ss1 + w[j];
        uint32_t new_e = tt2 ^ kp_sm3_rotl32(tt2, 9) ^ kp_sm3_rotl32(tt2, 17);
        d = c; c = kp_sm3_rotl32(b, 9); b = a; a = tt1;
        hh = g; g = kp_sm3_rotl32(f, 19); f = e; e = new_e;
    }

    /* rounds 16..63: FFj majority, GGj choose, Tj = T_UPPER */
    for (j = 16; j < 64; j++) {
        uint32_t t_j = (t != 0) ? t[j] : kp_sm3_k[j];
        uint32_t a12 = kp_sm3_rotl32(a, 12);
        uint32_t ss1 = kp_sm3_rotl32(a12 + e + t_j, 7);
        uint32_t ss2 = ss1 ^ a12;
        uint32_t tt1 = ((a & b) | (a & c) | (b & c)) + d + ss2 + (w[j] ^ w[j + 4]);
        uint32_t tt2 = ((e & f) | ((~e) & g)) + hh + ss1 + w[j];
        uint32_t new_e = tt2 ^ kp_sm3_rotl32(tt2, 9) ^ kp_sm3_rotl32(tt2, 17);
        d = c; c = kp_sm3_rotl32(b, 9); b = a; a = tt1;
        hh = g; g = kp_sm3_rotl32(f, 19); f = e; e = new_e;
    }

    /* restore state: h ^= round state, same as the source */
    h[0] ^= a; h[1] ^= b; h[2] ^= c; h[3] ^= d;
    h[4] ^= e; h[5] ^= f; h[6] ^= g; h[7] ^= hh;
}

uint64_t kp_sm3_block_compress_scalar(uint32_t *h, int64_t h_len,
                                      const uint8_t *p, int64_t p_len,
                                      const uint32_t *t, int64_t t_len)
{
    int64_t processed = 0;
    (void)h_len;
    while (p_len - processed >= 64) {
        kp_sm3_compress_one(h, p + processed, t_len >= 64 ? t : 0);
        processed += 64;
    }
    return (uint64_t)processed;
}
