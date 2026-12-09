#include <stdint.h>
#include <arm_neon.h>

/* NEON tier: 4 RGBA pixels (16 bytes) per iteration -> 16 float64.
 * byte*257 = (byte<<8) + byte on both 8-byte halves (VSHLL long shift +
 * zero-extend + lane-wise add, baseline NEON), then u16 -> u32 -> f32 -> f64
 * widening via VUXTL/VUXTL2, UCVTF and FCVTL/FCVTL2; every value stays below
 * 2^24 so the f32 intermediate step is lossless. */
void kp_px_rgba_f64_neon(double *dst, int64_t dlen, const uint8_t *src, int64_t slen) {
    int64_t n = slen < dlen / 4 ? slen : dlen / 4;
    int64_t i = 0;
    for (; i + 4 <= n; i += 4) {
        uint8x16_t b = vld1q_u8(src + 4 * i);
        uint16x8_t wlo = vaddq_u16(vshll_n_u8(vget_low_u8(b), 8), vmovl_u8(vget_low_u8(b)));
        uint16x8_t whi = vaddq_u16(vshll_n_u8(vget_high_u8(b), 8), vmovl_u8(vget_high_u8(b)));
        float32x4_t f0 = vcvtq_f32_u32(vmovl_u16(vget_low_u16(wlo)));
        float32x4_t f1 = vcvtq_f32_u32(vmovl_high_u16(wlo));
        float32x4_t f2 = vcvtq_f32_u32(vmovl_u16(vget_low_u16(whi)));
        float32x4_t f3 = vcvtq_f32_u32(vmovl_high_u16(whi));
        double *out = dst + 4 * i;
        vst1q_f64(out +  0, vcvt_f64_f32(vget_low_f32(f0)));
        vst1q_f64(out +  2, vcvt_high_f64_f32(f0));
        vst1q_f64(out +  4, vcvt_f64_f32(vget_low_f32(f1)));
        vst1q_f64(out +  6, vcvt_high_f64_f32(f1));
        vst1q_f64(out +  8, vcvt_f64_f32(vget_low_f32(f2)));
        vst1q_f64(out + 10, vcvt_high_f64_f32(f2));
        vst1q_f64(out + 12, vcvt_f64_f32(vget_low_f32(f3)));
        vst1q_f64(out + 14, vcvt_high_f64_f32(f3));
    }
    for (; i < n; i++) {
        const uint8_t *p = src + 4 * i;
        dst[4 * i + 0] = (double)((uint32_t)p[0] * 257u);
        dst[4 * i + 1] = (double)((uint32_t)p[1] * 257u);
        dst[4 * i + 2] = (double)((uint32_t)p[2] * 257u);
        dst[4 * i + 3] = (double)((uint32_t)p[3] * 257u);
    }
}
