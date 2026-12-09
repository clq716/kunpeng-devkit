/*
 * siphash-block-hash: scalar SipHash-2-4 kernels (64-bit PRF and 128-bit
 * variant), self-contained, C11, host-endianness independent via byte loads.
 *
 * Semantics pinned to the source Go package (lib/others/siphash):
 *   v0 = k0 ^ 0x736f6d6570736575
 *   v1 = k1 ^ 0x646f72616e646f6d   (128-bit variant additionally v1 ^= 0xee)
 *   v2 = k0 ^ 0x6c7967656e657261
 *   v3 = k1 ^ 0x7465646279746573
 * Compression per 8-byte little-endian word m: v3 ^= m; 2 rounds; v0 ^= m.
 * Final partial word: little-endian remaining bytes in bits 0..7*(rem-1),
 * byte 7 = uint8(total length) (len<<56). One extra compression pass on
 * that word, then:
 *   64-bit : v2 ^= 0xff; 4 rounds; return v0 ^ v1 ^ v2 ^ v3
 *   128-bit: v2 ^= 0xee; 4 rounds; r0 = v0 ^ v1 ^ v2 ^ v3;
 *            v1 ^= 0xdd; 4 rounds; r1 = v0 ^ v1 ^ v2 ^ v3; out = LE r0, LE r1
 * The digest-level blocks()/once()/finalize() steps are folded into the
 * one-shot entries: blocks() is the compression loop below and the final
 * buffer pass + v2 ^= 0xff is finalize(); kp_siphash_blocks_scalar exposes
 * blocks() alone for streaming callers that manage the 4-word state.
 */
#include <stdint.h>

#define KP_SIP_V0_INIT 0x736f6d6570736575ULL
#define KP_SIP_V1_INIT 0x646f72616e646f6dULL
#define KP_SIP_V2_INIT 0x6c7967656e657261ULL
#define KP_SIP_V3_INIT 0x7465646279746573ULL

static inline uint64_t kp_rotl64(uint64_t x, unsigned c)
{
	return (uint64_t)(x << c) | (x >> (64 - c));
}

static inline uint64_t kp_le64(const uint8_t *p)
{
	return (uint64_t)p[0]
	     | ((uint64_t)p[1] << 8)
	     | ((uint64_t)p[2] << 16)
	     | ((uint64_t)p[3] << 24)
	     | ((uint64_t)p[4] << 32)
	     | ((uint64_t)p[5] << 40)
	     | ((uint64_t)p[6] << 48)
	     | ((uint64_t)p[7] << 56);
}

/* One SipHash round (the ARX chain over the 4-word state). */
static inline void kp_sipround(uint64_t *v0, uint64_t *v1, uint64_t *v2, uint64_t *v3)
{
	*v0 += *v1;
	*v1 = kp_rotl64(*v1, 13);
	*v1 ^= *v0;
	*v0 = kp_rotl64(*v0, 32);

	*v2 += *v3;
	*v3 = kp_rotl64(*v3, 16);
	*v3 ^= *v2;

	*v0 += *v3;
	*v3 = kp_rotl64(*v3, 21);
	*v3 ^= *v0;

	*v2 += *v1;
	*v1 = kp_rotl64(*v1, 17);
	*v1 ^= *v2;
	*v2 = kp_rotl64(*v2, 32);
}

/* Compression loop over whole 8-byte words (mirrors blocks()/once()). */
static inline void kp_sip_compress(uint64_t *v0, uint64_t *v1, uint64_t *v2, uint64_t *v3,
				   const uint8_t *p, int64_t nblocks)
{
	int64_t i;

	for (i = 0; i < nblocks; i++) {
		uint64_t m = kp_le64(p + i * 8);

		*v3 ^= m;
		kp_sipround(v0, v1, v2, v3);
		kp_sipround(v0, v1, v2, v3);
		*v0 ^= m;
	}
}

/* Final partial word: remaining bytes little-endian, byte 7 = uint8(len). */
static inline uint64_t kp_sip_tail_word(const uint8_t *p, int64_t rem, uint64_t len_byte)
{
	uint64_t t = len_byte << 56;
	int64_t i;

	for (i = 0; i < rem; i++)
		t |= (uint64_t)p[i] << (8 * i);
	return t;
}

/* SipHash-2-4, 64-bit output. k is 16 key bytes (k0 = LE64(k[0:8]), k1 = LE64(k[8:16])). */
uint64_t kp_siphash_64_scalar(uint64_t k0, uint64_t k1, const uint8_t *p,
			      int64_t b_len)
{
	uint64_t v0, v1, v2, v3, t;
	int64_t nfull;
	int64_t rem;
	int64_t n = b_len;

	if (n < 0)
		n = 0;

	v0 = k0 ^ KP_SIP_V0_INIT;
	v1 = k1 ^ KP_SIP_V1_INIT;
	v2 = k0 ^ KP_SIP_V2_INIT;
	v3 = k1 ^ KP_SIP_V3_INIT;

	nfull = n >> 3;
	kp_sip_compress(&v0, &v1, &v2, &v3, p, nfull);

	rem = n - (nfull << 3);
	t = kp_sip_tail_word(p + (nfull << 3), rem, (uint64_t)n & 0xff);

	v3 ^= t;
	kp_sipround(&v0, &v1, &v2, &v3);
	kp_sipround(&v0, &v1, &v2, &v3);
	v0 ^= t;

	v2 ^= 0xff;
	kp_sipround(&v0, &v1, &v2, &v3);
	kp_sipround(&v0, &v1, &v2, &v3);
	kp_sipround(&v0, &v1, &v2, &v3);
	kp_sipround(&v0, &v1, &v2, &v3);

	return v0 ^ v1 ^ v2 ^ v3;
}

/* SipHash-2-4, 128-bit output written little-endian to out[16]. */
static void kp_siphash_128_scalar(uint8_t *out, uint64_t k0, uint64_t k1, const uint8_t *p, int64_t n)
{
	uint64_t v0, v1, v2, v3, t, r0, r1;
	int64_t nfull;
	int64_t rem;

	if (n < 0)
		n = 0;
	v0 = k0 ^ KP_SIP_V0_INIT;
	v1 = k1 ^ KP_SIP_V1_INIT;
	v2 = k0 ^ KP_SIP_V2_INIT;
	v3 = k1 ^ KP_SIP_V3_INIT;
	v1 ^= 0xee;

	nfull = n >> 3;
	kp_sip_compress(&v0, &v1, &v2, &v3, p, nfull);

	rem = n - (nfull << 3);
	t = kp_sip_tail_word(p + (nfull << 3), rem, (uint64_t)n & 0xff);

	v3 ^= t;
	kp_sipround(&v0, &v1, &v2, &v3);
	kp_sipround(&v0, &v1, &v2, &v3);
	v0 ^= t;

	v2 ^= 0xee;
	kp_sipround(&v0, &v1, &v2, &v3);
	kp_sipround(&v0, &v1, &v2, &v3);
	kp_sipround(&v0, &v1, &v2, &v3);
	kp_sipround(&v0, &v1, &v2, &v3);
	r0 = v0 ^ v1 ^ v2 ^ v3;

	v1 ^= 0xdd;
	kp_sipround(&v0, &v1, &v2, &v3);
	kp_sipround(&v0, &v1, &v2, &v3);
	kp_sipround(&v0, &v1, &v2, &v3);
	kp_sipround(&v0, &v1, &v2, &v3);
	r1 = v0 ^ v1 ^ v2 ^ v3;

	out[0] = (uint8_t)r0;
	out[1] = (uint8_t)(r0 >> 8);
	out[2] = (uint8_t)(r0 >> 16);
	out[3] = (uint8_t)(r0 >> 24);
	out[4] = (uint8_t)(r0 >> 32);
	out[5] = (uint8_t)(r0 >> 40);
	out[6] = (uint8_t)(r0 >> 48);
	out[7] = (uint8_t)(r0 >> 56);
	out[8] = (uint8_t)r1;
	out[9] = (uint8_t)(r1 >> 8);
	out[10] = (uint8_t)(r1 >> 16);
	out[11] = (uint8_t)(r1 >> 24);
	out[12] = (uint8_t)(r1 >> 32);
	out[13] = (uint8_t)(r1 >> 40);
	out[14] = (uint8_t)(r1 >> 48);
	out[15] = (uint8_t)(r1 >> 56);
}

/*
 * Digest-level blocks() step for streaming callers: compress nblocks
 * little-endian 8-byte words into the caller-held state v[4]
 * (v[0]..v[3] = v0..v3), updating v in place. Does not touch the length
 * tag or finalization; the caller folds the partial word + finalization
 * as in kp_siphash_64_scalar.
 */
static void kp_siphash_blocks_scalar(uint64_t v[4], const uint8_t *p, int64_t nblocks)
{
	uint64_t v0 = v[0], v1 = v[1], v2 = v[2], v3 = v[3];

	kp_sip_compress(&v0, &v1, &v2, &v3, p, nblocks);

	v[0] = v0;
	v[1] = v1;
	v[2] = v2;
	v[3] = v3;
}
