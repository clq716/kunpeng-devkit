#include <stdint.h>
#include "crypto_storage_ops.h"

/* dst[0..n) = src[0..n) over n little-endian 64-bit limbs: a fixed-width
 * field-element copy. Constant-time and full-width: no self-copy or empty
 * early-out, no data-dependent branches; limb bit patterns are copied
 * verbatim, independent of the numeric representation (Montgomery or
 * canonical form). dst may alias src exactly (identity); partial overlap is
 * out of contract; the shorter of the two slice lengths governs the limb
 * count and the remaining limbs of dst are left untouched. */
void FpfieldCopyNScalar(uint64_t *dst, int64_t dstlen, const uint64_t *src, int64_t srclen) {
    int64_t n = dstlen < srclen ? dstlen : srclen;
    kp_fp_copy_limb_u64(dst, src, n);
}
