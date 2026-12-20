#include "channels-u8.h"

void kp_channels_u8_to_f64x4(double *dst, const uint8_t *src, int64_t n) {
    // Interleave each channel with itself: b | (b << 8) = 257*b.
    // Input may alias output. Read both pixels, then store both, in that order.
    for (; n >= 2; n -= 2) {
        uint8x8_t bytes = vld1_u8(src);
        uint8x8x2_t pairs = vzip_u8(bytes, bytes);
        kp_store_pixel(dst, vmovl_u16(vreinterpret_u16_u8(pairs.val[0])));
        kp_store_pixel(dst + 4, vmovl_u16(vreinterpret_u16_u8(pairs.val[1])));
        src += 8;
        dst += 8;
    }
    if (n == 1) {
        uint8x8_t bytes = kp_load_pixel(src);
        kp_store_pixel(dst, vmovl_u16(vreinterpret_u16_u8(vzip1_u8(bytes, bytes))));
    }
}
