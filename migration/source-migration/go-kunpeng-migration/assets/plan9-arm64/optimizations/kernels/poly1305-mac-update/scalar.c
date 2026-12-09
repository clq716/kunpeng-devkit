#include <stdint.h>

#include "bitbuf_ops.h"
#include "crypto_storage_ops.h"

/* Streaming block update for a 130-bit polynomial message authentication
 * code over the prime 2^130 - 5 (the standard construction of RFC 8439).
 *
 * state is a caller-owned block of 5 uint64 limbs with the conventional
 * layout of the algorithm (never a project struct; the pointer carries the
 * whole contract):
 *   state[0..2] = accumulator h = h0 + h1*2^64 + h2*2^128, 0 <= h < 8*2^128
 *   state[3..4] = key r = r0 + r1*2^64, pre-clamped by the caller at
 *                 initialization (top 4 bits of both limbs clear, low bits
 *                 0..1 of r0 clear), so r < 2^61
 * Only state[0..2] are written back; state[3..4] stay read-only.
 *
 * msg/msg_len: any length. The call consumes floor(len/16) full 16-byte
 * blocks, each carrying the 2^128 padding bit, plus at most one trailing
 * partial block of len % 16 bytes, which is zero-padded and terminated
 * with a single 0x01 byte at position len % 16. A partial tail is
 * therefore final-only: buffering of intermediate incomplete chunks is
 * the caller's job (the usual Write/Sum split). msg_len == 0 leaves the
 * state untouched. msg must not alias state.
 *
 * Per block: h = ((h + m + 2^128) * r) mod 2^130 - 5, kept partially
 * reduced (h < 6*2^128 on exit, h2 <= 5) so the update can be called
 * repeatedly on streaming input and the h*r products never overflow 64
 * bits in their high limbs.
 *
 * Constant time: no secret-dependent branches or memory indexing; every
 * carry rides a comparison mask. The serial carry chains and the 3x2
 * schoolbook products are deliberately not vectorized. Stack use is one
 * 16-byte tail buffer, well inside the NOSPLIT 512-byte frame budget; no
 * scratch block is needed because all temporaries are register resident.
 */
void poly1305_mac_update_scalar(uint64_t *state, const uint8_t *msg, int64_t msg_len) {
    uint64_t h0 = state[0];
    uint64_t h1 = state[1];
    uint64_t h2 = state[2];
    const uint64_t r0 = state[3];
    const uint64_t r1 = state[4];

    while (msg_len > 0) {
        uint64_t m0, m1, pad;

        if (msg_len >= 16) {
            m0 = kp_load_le64(msg);
            m1 = kp_load_le64(msg + 8);
            pad = 1; /* the 2^128 bit of a full block */
            msg += 16;
            msg_len -= 16;
        } else {
            uint8_t buf[16];
            int64_t i;
            for (i = 0; i < 16; i++) {
                buf[i] = 0;
            }
            for (i = 0; i < msg_len; i++) {
                buf[i] = msg[i];
            }
            buf[msg_len] = 1; /* terminator just above the tail bytes */
            m0 = kp_load_le64(buf);
            m1 = kp_load_le64(buf + 8);
            pad = 0;
            msg_len = 0;
        }

        /* h += (m1:m0) + pad << 128, 3-limb add with masked carries. */
        {
            uint64_t s = h0 + m0;
            uint64_t c = s < h0;
            uint64_t t = h1 + m1;
            uint64_t c2 = t < h1;
            h0 = s;
            t += c;
            c2 += t < c;
            h1 = t;
            h2 += pad + c2;
        }

        /* h *= r over Z/2^130-5: six 128-bit wide products for the 3x2
         * limb schoolbook, column-summed with fully carried chains, then
         * the Crandall partial reduction 2^130 = 5 (mod 2^130 - 5).
         * The clamped key keeps every product high half below 2^61, so
         * the paired high-half sums below cannot wrap. */
        uint64_t p0lo, p0hi, p1lo, p1hi, p2lo, p2hi;
        uint64_t p3lo, p3hi, p4lo, p4hi, p5lo, p5hi;
        kp_u64_mul_wide(h0, r0, &p0lo, &p0hi);
        kp_u64_mul_wide(h1, r0, &p1lo, &p1hi);
        kp_u64_mul_wide(h2, r0, &p2lo, &p2hi);
        kp_u64_mul_wide(h0, r1, &p3lo, &p3hi);
        kp_u64_mul_wide(h1, r1, &p4lo, &p4hi);
        kp_u64_mul_wide(h2, r1, &p5lo, &p5hi);

        uint64_t t0 = p0lo;

        uint64_t t1 = p0hi + p1lo;
        uint64_t k1 = t1 < p0hi;
        uint64_t s1 = t1 + p3lo;
        k1 += s1 < t1;
        t1 = s1;

        uint64_t t2 = p1hi + p3hi; /* < 2^62 under the clamp, no wrap */
        uint64_t k2 = 0;
        uint64_t u2 = t2 + p2lo;
        k2 += u2 < t2;
        uint64_t v2 = u2 + p4lo;
        k2 += v2 < u2;
        uint64_t w2 = v2 + k1;
        k2 += w2 < v2;
        t2 = w2;

        uint64_t t3 = p2hi + p4hi; /* < 2^62 under the clamp, no wrap */
        uint64_t k3 = 0;
        uint64_t u3 = t3 + p5lo;
        k3 += u3 < t3;
        uint64_t v3 = u3 + k2;
        k3 += v3 < u3;
        t3 = v3;

        uint64_t t4 = p5hi + k3; /* provably 0 under the contract bounds */

        /* Split the column value at 2^130: keep the low 130 bits and add
         * 5 * (T >> 130) as 4*X + X with X = T >> 130, using the
         * reduction identity 2^130 = 5 (mod 2^130 - 5). */
        h0 = t0;
        h1 = t1;
        h2 = t2 & 3;
        {
            uint64_t xlo = (t2 >> 2) | ((t3 & 3) << 62);
            uint64_t xhi = (t3 >> 2) | ((t4 & 3) << 62);

            /* h += 4*X */
            uint64_t q0 = xlo << 2;
            uint64_t q1 = (xlo >> 62) | (xhi << 2);
            uint64_t s = h0 + q0;
            uint64_t c = s < h0;
            h0 = s;
            s = h1 + q1;
            uint64_t c2 = s < h1;
            s += c;
            c2 += s < c;
            h1 = s;
            h2 += c2;

            /* h += X */
            s = h0 + xlo;
            c = s < h0;
            h0 = s;
            s = h1 + xhi;
            c2 = s < h1;
            s += c;
            c2 += s < c;
            h1 = s;
            h2 += c2;
        }
    }

    state[0] = h0;
    state[1] = h1;
    state[2] = h2;
}
