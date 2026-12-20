#ifndef KP_CHANNELS_U8_H
#define KP_CHANNELS_U8_H

#include <arm_neon.h>

// A tail pixel may end exactly at a page boundary. src need not be aligned.
static inline uint8x8_t kp_load_pixel(const uint8_t *src) {
    uint32_t word;
    __builtin_memcpy(&word, src, sizeof(word));
    return vcreate_u8(word);
}

// The product and quotient fit exactly in binary64.
static inline void kp_store_pixel(double *dst, uint32x4_t rgba) {
    vst1q_f64(dst, vcvtq_f64_u64(vmovl_u32(vget_low_u32(rgba))));
    vst1q_f64(dst + 2, vcvtq_f64_u64(vmovl_high_u32(rgba)));
}
#endif
