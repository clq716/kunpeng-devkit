#include <stdint.h>

/* Coverage accumulator for span rasterization.
 *
 * Folds w signed fixed-point span deltas (src) into the 8-bit coverage
 * buffer (dst). For each element j the running sum c wraps in 32-bit
 * two's-complement arithmetic, then the value is rescaled to 8 bits by a
 * logical right shift of 2*phi-8 (phi fractional bits, default phi=10 so
 * shift=12) and clamped with an unsigned min against 255. dst[j] never
 * receives a plain truncation of c: wrap happens first, abs second.
 *
 * The call is a no-op unless both buffers can hold all w elements;
 * exactly the first w bytes of dst are written. */
#define RASTER_COVERAGE_ACCUM_SHIFT 12

void RasterCoverageAccumScalar(uint8_t *dst, int64_t dlen, const int32_t *src, int64_t slen, int64_t w) {
    if (w <= 0) return;
    if (dlen < w || slen < w) return;
    uint32_t acc = 0;
    for (int64_t j = 0; j < w; j++) {
        acc += (uint32_t)src[j]; /* wrapping 32-bit add */
        int32_t c = (int32_t)acc;
        uint32_t a = (c < 0) ? (0u - (uint32_t)c) : (uint32_t)c; /* abs in unsigned domain */
        uint32_t y = a >> RASTER_COVERAGE_ACCUM_SHIFT;
        if (y > 255u) y = 255u; /* unsigned clamp */
        dst[j] = (uint8_t)y;
    }
}
