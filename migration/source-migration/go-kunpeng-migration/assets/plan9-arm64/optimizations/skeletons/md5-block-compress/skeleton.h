/* Parameterized MD5 (RFC 1321) 64-byte block compression skeleton.
 *
 * The 4-word little-endian state is passed by pointer, so any caller-owned
 * digest struct can drive it; this header never references caller struct
 * layouts or offsets. Consumes only floor(len / 64) whole blocks; the tail
 * bytes and padding belong to the caller's message-schedule layer.
 *
 * SPDX-License-Identifier: MulanPSL-2.0
 */
#ifndef KUNPENG_TEMPLATE_MD5_BLOCK_COMPRESS_H
#define KUNPENG_TEMPLATE_MD5_BLOCK_COMPRESS_H

#include <stddef.h>
#include <stdint.h>

#include "hash_ops.h"

#define KP_MD5_BLOCK_BYTES 64u
#define KP_MD5_STATE_WORDS 4u

/* Full 64-step compression over the leading whole blocks of p, updating
 * state[0..3] in place. len is truncated down to a multiple of 64, matching
 * the reference block() contract where the caller owns padding. */
static inline void kp_md5_compress(uint32_t state[KP_MD5_STATE_WORDS], const uint8_t *p, size_t len) {
    /* RFC 1321 sine table T[1..64]. */
    static const uint32_t k_tab[64] = {
        0xd76aa478u, 0xe8c7b756u, 0x242070dbu, 0xc1bdceeeu,
        0xf57c0fafu, 0x4787c62au, 0xa8304613u, 0xfd469501u,
        0x698098d8u, 0x8b44f7afu, 0xffff5bb1u, 0x895cd7beu,
        0x6b901122u, 0xfd987193u, 0xa679438eu, 0x49b40821u,
        0xf61e2562u, 0xc040b340u, 0x265e5a51u, 0xe9b6c7aau,
        0xd62f105du, 0x02441453u, 0xd8a1e681u, 0xe7d3fbc8u,
        0x21e1cde6u, 0xc33707d6u, 0xf4d50d87u, 0x455a14edu,
        0xa9e3e905u, 0xfcefa3f8u, 0x676f02d9u, 0x8d2a4c8au,
        0xfffa3942u, 0x8771f681u, 0x6d9d6122u, 0xfde5380cu,
        0xa4beea44u, 0x4bdecfa9u, 0xf6bb4b60u, 0xbebfbc70u,
        0x289b7ec6u, 0xeaa127fau, 0xd4ef3085u, 0x04881d05u,
        0xd9d4d039u, 0xe6db99e5u, 0x1fa27cf8u, 0xc4ac5665u,
        0xf4292244u, 0x432aff97u, 0xab9423a7u, 0xfc93a039u,
        0x655b59c3u, 0x8f0ccc92u, 0xffeff47du, 0x85845dd1u,
        0x6fa87e4fu, 0xfe2ce6e0u, 0xa3014314u, 0x4e0811a1u,
        0xf7537e82u, 0xbd3af235u, 0x2ad7d2bbu, 0xeb86d391u
    };
    /* Per-round rotate amounts: 7,12,17,22 | 5,9,14,20 | 4,11,16,23 | 6,10,15,21. */
    static const uint8_t s_tab[64] = {
        7, 12, 17, 22, 7, 12, 17, 22, 7, 12, 17, 22, 7, 12, 17, 22,
        5, 9, 14, 20, 5, 9, 14, 20, 5, 9, 14, 20, 5, 9, 14, 20,
        4, 11, 16, 23, 4, 11, 16, 23, 4, 11, 16, 23, 4, 11, 16, 23,
        6, 10, 15, 21, 6, 10, 15, 21, 6, 10, 15, 21, 6, 10, 15, 21
    };

    uint32_t a = state[0];
    uint32_t b = state[1];
    uint32_t c = state[2];
    uint32_t d = state[3];
    size_t n = len & ~(size_t)(KP_MD5_BLOCK_BYTES - 1u);

    for (size_t off = 0; off < n; off += KP_MD5_BLOCK_BYTES) {
        const uint8_t *q = p + off;
        uint32_t x[16];
        uint32_t a0 = a, b0 = b, c0 = c, d0 = d;
        unsigned i;

        for (i = 0; i < 16; i++) {
            __builtin_memcpy(&x[i], q + 4u * i, 4u);
        }

        /* Round 1: F(b,c,d) = ((c^d)&b)^d, message word i. */
        for (i = 0; i < 16; i++) {
            uint32_t t = a + (((c ^ d) & b) ^ d) + k_tab[i] + x[i];
            a = d; d = c; c = b;
            b += kp_rotl32_scalar(t, s_tab[i]);
        }
        /* Round 2: G(b,c,d) = ((b^c)&d)^c, message word (5i+1) mod 16. */
        for (i = 0; i < 16; i++) {
            uint32_t t = a + (((b ^ c) & d) ^ c) + k_tab[16u + i] + x[(5u * i + 1u) & 15u];
            a = d; d = c; c = b;
            b += kp_rotl32_scalar(t, s_tab[16u + i]);
        }
        /* Round 3: H(b,c,d) = b^c^d, message word (3i+5) mod 16. */
        for (i = 0; i < 16; i++) {
            uint32_t t = a + (b ^ c ^ d) + k_tab[32u + i] + x[(3u * i + 5u) & 15u];
            a = d; d = c; c = b;
            b += kp_rotl32_scalar(t, s_tab[32u + i]);
        }
        /* Round 4: I(b,c,d) = c^(b|~d), message word (7i) mod 16. */
        for (i = 0; i < 16; i++) {
            uint32_t t = a + (c ^ (b | ~d)) + k_tab[48u + i] + x[(7u * i) & 15u];
            a = d; d = c; c = b;
            b += kp_rotl32_scalar(t, s_tab[48u + i]);
        }

        a += a0;
        b += b0;
        c += c0;
        d += d0;
    }

    state[0] = a;
    state[1] = b;
    state[2] = c;
    state[3] = d;
}

#endif /* KUNPENG_TEMPLATE_MD5_BLOCK_COMPRESS_H */
