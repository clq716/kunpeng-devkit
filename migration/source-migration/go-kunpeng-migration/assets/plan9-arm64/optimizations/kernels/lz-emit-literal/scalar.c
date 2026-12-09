#include <stdint.h>
#include "codec_ops.h"

/* Emit one line-format literal block into dst.
 *
 * Wire format: the first byte carries the 2-bit block tag 00 in its top bits
 * and the 6-bit length field in its low bits; the field stores len-1. For
 * len-1 >= 60 the first byte becomes the escaped tag (60..63) << 2 and the
 * field follows as 1/2/3/4 little-endian bytes (header of 2/3/4/5 bytes).
 * The literal body is appended verbatim after the header.
 *
 * Writes exactly header + lit_len bytes to dst (caller must reserve
 * headroom, at least 5 bytes when the length is unbounded) and reads exactly
 * lit_len bytes from lit. lit_len <= 0 returns 0 and writes nothing.
 * Returns header + lit_len. */
int64_t kp_lz_emit_literal_scalar(uint8_t *dst, int64_t dst_len, const uint8_t *lit, int64_t lit_len) {
    if (lit_len <= 0) {
        return 0;
    }
    {
        uint32_t m = (uint32_t)(lit_len - 1);
        int64_t hdr_bytes = (m <= 60) ? 1 : (m <= 255) ? 2 : (m <= 65535) ? 3 : 4;
        if (hdr_bytes + 1 > dst_len || lit_len > dst_len - hdr_bytes - 1) {
            return 0; /* insufficient capacity: write nothing (guard-page safe) */
        }
    }
    uint32_t n = (uint32_t)(lit_len - 1);
    int64_t hdr;
    if (n < 60u) {
        dst[0] = (uint8_t)(n << 2);
        hdr = 1;
    } else if (n < 256u) {
        dst[0] = 0xF0u;
        dst[1] = (uint8_t)n;
        hdr = 2;
    } else if (n < 65536u) {
        dst[0] = 0xF4u;
        kp_put_le16_scalar(dst + 1, (uint16_t)n);
        hdr = 3;
    } else if (n < 0x1000000u) {
        dst[0] = 0xF8u;
        kp_put_le24_scalar(dst + 1, n);
        hdr = 4;
    } else {
        dst[0] = 0xFCu;
        kp_put_le32_scalar(dst + 1, n);
        hdr = 5;
    }
    for (int64_t i = 0; i < lit_len; i++) {
        dst[hdr + i] = lit[i];
    }
    return hdr + lit_len;
}

