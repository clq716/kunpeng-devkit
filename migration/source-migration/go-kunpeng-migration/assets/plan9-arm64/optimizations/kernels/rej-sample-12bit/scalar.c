#include <stdint.h>

/* Rejection-uniform sampling: expand a uniform byte stream into coefficients
 * in [0, q) by reading packed little-endian 12-bit fields and rejecting every
 * field whose value is >= q. The output is a caller-owned uint16 buffer
 * parameterized as (out, outlen) with a caller-supplied write position
 * start; the sampler returns the number of accepted coefficients appended,
 * so any outer ring-degree or coefficient-array layout stays outside this
 * kernel (no private struct layout is embedded here).
 *
 * Field layout, 3 input bytes per group with 2 candidates:
 *   d1 = uint16_le(buf[i+0], buf[i+1]) & 0xFFF   (stream bits 12*i .. 12*i+11)
 *   d2 = uint16_le(buf[i+1], buf[i+2]) >> 4      (stream bits 12*i+12 .. 12*i+23)
 * The two candidates of one group share the middle byte; both are decoded
 * before any store, so a store can never corrupt the pending candidate.
 * Bytes beyond 3*floor(buflen/3) carry no candidate and are ignored (the
 * stream contract keeps buflen a multiple of 3).
 *
 * Accept rule is one unsigned compare: candidate < q. The canonical
 * instance is q = 3329 on a 12-bit stream; the code path is generic in the
 * threshold (q > 4095 accepts every 12-bit field, q = 0 accepts none).
 *
 * Two stop conditions are checked around every store: input groups
 * exhausted and output full. When the output fills after the first
 * candidate of a group the second is skipped, mirroring the reference
 * oracle exactly.
 *
 * Fast path: with exactly 24 input bytes and capacity for all 16
 * candidates of the block (start <= outlen - 16), eight groups are decoded
 * straight-line with the capacity pre-checked once; per-candidate rejection
 * tests stay, per-candidate capacity tests drop out because the block can
 * never exceed the pre-checked room. Every other input shape takes the
 * bounds-checked loop with identical results.
 *
 * Not constant-time: the accepted count and the store pattern depend on the
 * stream contents, which is inherent to rejection sampling; callers feed
 * public pseudorandom expansion output only.
 *
 * Contract: out[0..outlen) and buf[0..buflen) must not overlap; 0 <= start
 * <= outlen (negative start is clamped to 0, start >= outlen accepts
 * nothing). Reads never pass 3*floor(buflen/3) bytes and writes never pass
 * out + start + accepted - 1, so a guard page behind either buffer is safe.
 * No large temporaries are materialized, so the ported Plan 9 body fits the
 * 512-byte NOSPLIT frame budget with a zero-sized frame.
 */

/* Decode both 12-bit candidates of the 3-byte group at p. Shared middle
 * byte: d1 owns bits 0..11 of the little-endian window at p, d2 owns bits
 * 12..23 of the window starting one byte later. */
static inline void rej12_decode_group(const uint8_t *p, uint32_t *d1, uint32_t *d2) {
    uint32_t w0 = (uint32_t)p[0] | ((uint32_t)p[1] << 8);
    uint32_t w1 = (uint32_t)p[1] | ((uint32_t)p[2] << 8);
    *d1 = w0 & 0x0FFFu;
    *d2 = w1 >> 4;
}

int64_t RejSample12BitScalar(uint16_t *out, int64_t outlen, int64_t start, const uint8_t *buf, int64_t buflen, uint16_t q) {
    if (start < 0) {
        start = 0;
    }
    if (start >= outlen) {
        return 0;
    }
    if (buflen < 0) {
        buflen = 0;
    }
    int64_t written = start;
    int64_t groups = buflen / 3;
    uint32_t qcmp = (uint32_t)q;
    int64_t gi = 0;

    if (buflen == 24 && start <= outlen - 16) {
        /* Capacity for the whole 16-candidate block is pre-checked once. */
#define REJ12_EMIT(p_)                                                       \
        do {                                                                 \
            uint32_t da_, db_;                                               \
            rej12_decode_group((p_), &da_, &db_);                            \
            if (da_ < qcmp) {                                                \
                out[start] = (uint16_t)da_;                                  \
                start++;                                                     \
            }                                                                \
            if (db_ < qcmp) {                                                \
                out[start] = (uint16_t)db_;                                  \
                start++;                                                     \
            }                                                                \
        } while (0)
        REJ12_EMIT(buf);
        REJ12_EMIT(buf + 3);
        REJ12_EMIT(buf + 6);
        REJ12_EMIT(buf + 9);
        REJ12_EMIT(buf + 12);
        REJ12_EMIT(buf + 15);
        REJ12_EMIT(buf + 18);
        REJ12_EMIT(buf + 21);
#undef REJ12_EMIT
        return start - written;
    }

    for (; gi < groups; gi++) {
        if (start >= outlen) {
            break;
        }
        uint32_t da, db;
        rej12_decode_group(buf + 3 * gi, &da, &db);
        if (da < qcmp) {
            out[start] = (uint16_t)da;
            start++;
            if (start >= outlen) {
                break;
            }
        }
        if (db < qcmp) {
            out[start] = (uint16_t)db;
            start++;
        }
    }
    return start - written;
}
