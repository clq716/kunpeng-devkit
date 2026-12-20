#include "channels-u8.h"

// m = (2^32-1)/255. For 0 <= x <= 255*65535, the fractional term
// ((x%255)+1-(x+1)/2^32)/255 lies in [0,1), so this gives floor(x/255).
static inline uint32x4_t kp_divide255(uint32x4_t x) {
    uint32x4_t next = vaddq_u32(x, vdupq_n_u32(1));
    uint64x2_t lo = vmull_n_u32(vget_low_u32(next), 0x01010101u);
    uint64x2_t hi = vmull_high_n_u32(next, 0x01010101u);
    return vuzp2q_u32(vreinterpretq_u32_u64(lo), vreinterpretq_u32_u64(hi));
}

void kp_premul_u8_to_f64x4(double *dst, const uint8_t *src, int64_t n) {
    for (; n > 0; --n) {
        uint16x4_t rgba = vget_low_u16(vmovl_u8(kp_load_pixel(src)));
        uint16x4_t alpha = vmul_n_u16(vdup_lane_u16(rgba, 3), 257);
        // Supply an opaque factor to keep alpha at a*257 after division.
        uint32x4_t product = vmull_u16(vset_lane_u16(255, rgba, 3), alpha);
        kp_store_pixel(dst, kp_divide255(product));
        src += 4;
        dst += 4;
    }
}
