#include <stdint.h>
#include <arm_neon.h>

/* Running coverage of a span: the deltas are added in source order with one rounding per element, exactly like a
 * sequential loop, and only the independent steps (absolute value, clamp to 1, scale, truncate) are vectorised.
 * Adding the deltas in groups would round differently and change some output bytes by one.
 *
 * The scale is the largest float below 256, so full coverage gives 255. */
static inline uint16x4_t kp_coverage4(float a, float b, float c, float d) {
    float32x4_t v = vsetq_lane_f32(d, vsetq_lane_f32(c, vsetq_lane_f32(b, vdupq_n_f32(a), 1), 2), 3);
    v = vminq_f32(vabsq_f32(v), vdupq_n_f32(1.0f));
    return vmovn_u32(vcvtq_u32_f32(vmulq_n_f32(v, 255.99998f)));
}

void RasterCoverageAccumF32NEON(uint8_t *dst, int64_t dlen, const float *src, int64_t slen) {
    if (dlen < slen) return;
    float acc = 0.0f;
    int64_t i = 0;
    for (; i + 8 <= slen; i += 8) {
        float s0 = acc + src[i], s1 = s0 + src[i + 1], s2 = s1 + src[i + 2], s3 = s2 + src[i + 3];
        float s4 = s3 + src[i + 4], s5 = s4 + src[i + 5], s6 = s5 + src[i + 6], s7 = s6 + src[i + 7];
        acc = s7;
        vst1_u8(dst + i, vmovn_u16(vcombine_u16(kp_coverage4(s0, s1, s2, s3), kp_coverage4(s4, s5, s6, s7))));
    }
    for (; i < slen; i++) {
        acc += src[i];
        float a = acc < 0.0f ? -acc : acc;
        if (a > 1.0f) a = 1.0f;
        dst[i] = (uint8_t)(uint32_t)(255.99998f * a);
    }
}
