#include <stdint.h>

/* Running coverage of a span: the deltas are added in source order with one rounding per element, exactly like a
 * sequential loop, and only the independent steps (absolute value, clamp to 1, scale, truncate) are vectorised.
 * Adding the deltas in groups would round differently and change some output bytes by one.
 *
 * The scale is the largest float below 256, so full coverage gives 255. */
void RasterCoverageAccumF32Scalar(uint8_t *dst, int64_t dlen, const float *src, int64_t slen) {
    if (dlen < slen) return;
    float acc = 0.0f;
    for (int64_t i = 0; i < slen; i++) {
        acc += src[i];
        float a = acc < 0.0f ? -acc : acc;
        if (a > 1.0f) a = 1.0f;
        dst[i] = (uint8_t)(uint32_t)(255.99998f * a);
    }
}
