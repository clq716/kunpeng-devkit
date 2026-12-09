#include <stdint.h>

/* RGBA 8-bit pixel block to float64 quad conversion, byte order preserving:
 * for pixel i in [0, n), n = min(slen, dlen/4):
 *   dst[4*i + j] = (double)((uint32_t)src[4*i + j] * 257u)  for j = 0..3
 * The scale factor 257 (0x101) maps an 8-bit channel onto the full
 * [0, 65535] RGBA64 range; the f64 conversion is exact. Channel order is
 * copied as-is (RGBA, BGRA and NRGBA byte streams all share this kernel;
 * only the caller's channel interpretation differs). n = 0 writes nothing. */
void kp_px_rgba_f64_scalar(double *dst, int64_t dlen, const uint8_t *src, int64_t slen) {
    int64_t n = slen < dlen / 4 ? slen : dlen / 4;
    for (int64_t i = 0; i < n; i++) {
        const uint8_t *p = src + 4 * i;
        dst[4 * i + 0] = (double)((uint32_t)p[0] * 257u);
        dst[4 * i + 1] = (double)((uint32_t)p[1] * 257u);
        dst[4 * i + 2] = (double)((uint32_t)p[2] * 257u);
        dst[4 * i + 3] = (double)((uint32_t)p[3] * 257u);
    }
}
