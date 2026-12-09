#include <stdint.h>
#include <arm_neon.h>

/* NEON tier: 8 gray bytes per iteration -> 32 float64.
 * byte*257 = (byte<<8) + byte via one VSHLL long shift plus one zero-extend
 * (vmovl_u8) and a lane-wise add, all baseline NEON with no feature macros.
 * Widening chain u16 -> u32 -> f32 -> f64 is exact because every value stays
 * below 2^24; each f64 result is duplicated to an RGBA quad with
 * vdupq_laneq_f64 before the four q-register stores. */
void kp_px_gray_f64_neon(double *dst, int64_t dlen, const uint8_t *src, int64_t slen) {
    int64_t n = slen < dlen / 4 ? slen : dlen / 4;
    int64_t i = 0;
    for (; i + 8 <= n; i += 8) {
        uint8x8_t b = vld1_u8(src + i);
        uint16x8_t w = vaddq_u16(vshll_n_u8(b, 8), vmovl_u8(b));
        uint32x4_t u0 = vmovl_u16(vget_low_u16(w));
        uint32x4_t u1 = vmovl_high_u16(w);
        float32x4_t f0 = vcvtq_f32_u32(u0);
        float32x4_t f1 = vcvtq_f32_u32(u1);
        float64x2_t d0 = vcvt_f64_f32(vget_low_f32(f0));
        float64x2_t d1 = vcvt_high_f64_f32(f0);
        float64x2_t d2 = vcvt_f64_f32(vget_low_f32(f1));
        float64x2_t d3 = vcvt_high_f64_f32(f1);
        /* byte i+j expands to the RGBA quad dst[4*(i+j) .. +3]; each f64x2
         * register lane is stored twice to fill one full quad. */
        double *out = dst + 4 * i;
        vst1q_f64(out +  0, vdupq_laneq_f64(d0, 0));
        vst1q_f64(out +  2, vdupq_laneq_f64(d0, 0));
        vst1q_f64(out +  4, vdupq_laneq_f64(d0, 1));
        vst1q_f64(out +  6, vdupq_laneq_f64(d0, 1));
        vst1q_f64(out +  8, vdupq_laneq_f64(d1, 0));
        vst1q_f64(out + 10, vdupq_laneq_f64(d1, 0));
        vst1q_f64(out + 12, vdupq_laneq_f64(d1, 1));
        vst1q_f64(out + 14, vdupq_laneq_f64(d1, 1));
        vst1q_f64(out + 16, vdupq_laneq_f64(d2, 0));
        vst1q_f64(out + 18, vdupq_laneq_f64(d2, 0));
        vst1q_f64(out + 20, vdupq_laneq_f64(d2, 1));
        vst1q_f64(out + 22, vdupq_laneq_f64(d2, 1));
        vst1q_f64(out + 24, vdupq_laneq_f64(d3, 0));
        vst1q_f64(out + 26, vdupq_laneq_f64(d3, 0));
        vst1q_f64(out + 28, vdupq_laneq_f64(d3, 1));
        vst1q_f64(out + 30, vdupq_laneq_f64(d3, 1));
    }
    for (; i < n; i++) {
        double v = (double)((uint32_t)src[i] * 257u);
        dst[4 * i + 0] = v;
        dst[4 * i + 1] = v;
        dst[4 * i + 2] = v;
        dst[4 * i + 3] = v;
    }
}
