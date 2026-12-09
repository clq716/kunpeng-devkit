#include <stdint.h>

/* Grayscale 8-bit pixel to RGBA float64 quad expansion:
 * for i in [0, n), n = min(slen, dlen/4):
 *   v = (double)((uint32_t)src[i] * 257u)
 *   dst[4*i + j] = v  for j = 0..3   (R = G = B = A channels)
 * The scale factor 257 (0x101) maps an 8-bit channel value onto the full
 * [0, 65535] RGBA64 range and the f64 conversion is exact (65275 < 2^53).
 * n = 0 writes nothing; only the first 4*n elements of dst are written. */
void kp_px_gray_f64_scalar(double *dst, int64_t dlen, const uint8_t *src, int64_t slen) {
    int64_t n = slen < dlen / 4 ? slen : dlen / 4;
    for (int64_t i = 0; i < n; i++) {
        double v = (double)((uint32_t)src[i] * 257u);
        dst[4 * i + 0] = v;
        dst[4 * i + 1] = v;
        dst[4 * i + 2] = v;
        dst[4 * i + 3] = v;
    }
}
