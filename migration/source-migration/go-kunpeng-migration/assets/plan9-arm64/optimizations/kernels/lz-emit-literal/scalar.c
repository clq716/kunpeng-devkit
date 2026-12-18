#include <stdint.h>
#include "codec_ops.h"

/* Disjoint slices. A rejected length or insufficient dst leaves dst unchanged.
 * Otherwise write exactly the header and literal and return their total size. */
int64_t kp_lz_emit_literal_scalar(uint8_t *dst, int64_t dst_len, const uint8_t *lit, int64_t lit_len) {
    const int64_t hdr = kp_lz_literal_header(dst, dst_len, lit_len);
    if (hdr == 0) {
        return 0;
    }
    for (int64_t i = 0; i < lit_len; i++) {
        dst[hdr + i] = lit[i];
    }
    return hdr + lit_len;
}
