/* Synthetic large multi-variant state-machine stress fixture for c2plan9 --batch.
 * Lives strictly in external selftest fixtures/ (never inside go-kunpeng-migration).
 * Exercises:
 *   1. High register pressure (16+ accumulators) -> Clang stack spills + paired fp
 *   2. 14-case dense switch -> verifies -fno-jump-tables (no .LJTI relocations)
 *   3. building-blocks headers (`bitbuf_ops.h` & `match_ops.h`, zero memmove)
 *   4. Multi-variant compile-time macros (VAR_SAFE=0/1 x VAR_LTE56=0/1)
 */
#include <stdint.h>
#include "bitbuf_ops.h"
#include "match_ops.h"

#ifndef VAR_SAFE
#define VAR_SAFE 1
#endif
#ifndef VAR_LTE56
#define VAR_LTE56 0
#endif

typedef struct {
    const uint8_t *src;
    uint64_t       src_len;
    uint8_t       *dst;
    uint64_t       dst_cap;
    uint64_t       written;
    uint64_t       checksum;
} sm_ctx_t;

int64_t sm_exec_variant(sm_ctx_t *ctx) {
    const uint8_t *src = ctx->src;
    uint64_t slen = ctx->src_len;
    uint8_t *dst = ctx->dst;
    uint64_t dcap = ctx->dst_cap;
    if (slen == 0 || dcap == 0) {
        ctx->written = 0;
        ctx->checksum = 0;
        return 0;
    }

    uint64_t pos = 0;
    uint64_t out = 0;
    uint64_t a0 = 0x1111, a1 = 0x2222, a2 = 0x3333, a3 = 0x4444;
    uint64_t a4 = 0x5555, a5 = 0x6666, a6 = 0x7777, a7 = 0x8888;
    uint64_t a8 = 0x9999, a9 = 0xaaaa, a10 = 0xbbbb, a11 = 0xcccc;
    uint64_t a12 = 0xdddd, a13 = 0xeeee, a14 = 0x1234, a15 = 0x5678;

    uint64_t br_bits = 0;
    uint32_t br_nbits = 0;
    (void)kp_load_le32; /* ensure bitbuf_ops.h compiles cleanly under -ffreestanding */

    while (pos < slen && out < dcap) {
        uint8_t op = src[pos];
        uint64_t lit_len = (uint64_t)((op >> 4) & 7);
        uint64_t match_len = (uint64_t)(op & 7) + 1;
        pos++;

        if (lit_len > 0) {
            uint64_t avail = slen - pos;
            uint64_t space = dcap - out;
            if (lit_len > avail) lit_len = avail;
            if (lit_len > space) lit_len = space;
#if VAR_SAFE
            kp_copy_nonoverlap_neon(dst + out, src + pos, (int64_t)lit_len);
#else
            if (out + lit_len + 16 <= dcap && pos + lit_len + 16 <= slen) {
                kp_copy_nonoverlap_neon(dst + out, src + pos, (int64_t)lit_len);
            } else {
                for (uint64_t k = 0; k < lit_len; k++) dst[out + k] = src[pos + k];
            }
#endif
            pos += lit_len;
            out += lit_len;
        }

        br_bits ^= ((uint64_t)op << (br_nbits & 31));
        br_nbits = (br_nbits + 5) & 63;

        /* Dense switch (> 12 cases) to force jump-table lowering check under Clang -O3 */
        switch (op & 15) {
            case 0:  a0  += br_bits + 1;   a1  ^= a0;  break;
            case 1:  a2  += br_bits + 3;   a3  ^= a2;  break;
            case 2:  a4  += br_bits + 5;   a5  ^= a4;  break;
            case 3:  a6  += br_bits + 7;   a7  ^= a6;  break;
            case 4:  a8  += br_bits + 11;  a9  ^= a8;  break;
            case 5:  a10 += br_bits + 13;  a11 ^= a10; break;
            case 6:  a12 += br_bits + 17;  a13 ^= a12; break;
            case 7:  a14 += br_bits + 19;  a15 ^= a14; break;
            case 8:  a0  ^= (a2  + op);    a4  += a1;  break;
            case 9:  a3  ^= (a5  + op);    a7  += a6;  break;
            case 10: a8  ^= (a10 + op);    a12 += a9;  break;
            case 11: a11 ^= (a13 + op);    a15 += a14; break;
            case 12: a1  += (a15 ^ pos);   a6  += out; break;
            case 13: a5  += (a11 ^ out);   a9  += pos; break;
            default: a14 += (uint64_t)op * (VAR_LTE56 ? 31ULL : 131ULL); break;
        }

        if (out > 0 && out < dcap) {
            int64_t off = (int64_t)((op & 3) + 1);
            if (off > (int64_t)out) off = (int64_t)out;
            uint64_t mlen = match_len;
            if (mlen > dcap - out) mlen = dcap - out;
#if VAR_SAFE
            kp_match_copy_exact(dst + out, off, (int64_t)mlen);
#else
            if (out + mlen + 16 <= dcap && off >= 16) {
                kp_match_copy_wild16(dst + out, off, (int64_t)mlen);
            } else {
                kp_match_copy_exact(dst + out, off, (int64_t)mlen);
            }
#endif
            out += mlen;
        }
    }

    uint64_t acc = a0 + a1 + a2 + a3 + a4 + a5 + a6 + a7 +
                   a8 + a9 + a10 + a11 + a12 + a13 + a14 + a15 +
                   (uint64_t)VAR_SAFE * 1009ULL + (uint64_t)VAR_LTE56 * 2027ULL;
    ctx->written = out;
    ctx->checksum = acc;
    return (int64_t)out;
}
