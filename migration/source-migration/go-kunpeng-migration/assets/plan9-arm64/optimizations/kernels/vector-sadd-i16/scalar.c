#include <stdint.h>

/* In-place element-wise saturating addition of signed 16-bit lanes:
 * dst[i] = sat_s16(dst[i] + src[i]) for i in [0, n), n = min(dlen, slen).
 * Each sum is computed in 32 bits and clamped to [-32768, 32767], matching
 * the saturating SIMD semantics of the vector tier. n = 0 writes nothing;
 * only active elements are written. */
void kp_vsadd_i16_scalar(int16_t *dst, int64_t dlen, const int16_t *src, int64_t slen) {
    int64_t n = dlen < slen ? dlen : slen;
    for (int64_t i = 0; i < n; i++) {
        int32_t s = (int32_t)dst[i] + (int32_t)src[i];
        if (s > 32767) {
            s = 32767;
        } else if (s < -32768) {
            s = -32768;
        }
        dst[i] = (int16_t)s;
    }
}
