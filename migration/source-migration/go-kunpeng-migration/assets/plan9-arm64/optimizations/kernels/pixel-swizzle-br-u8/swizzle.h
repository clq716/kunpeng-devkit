#ifndef KP_PIXEL_SWIZZLE_BR_U8_H
#define KP_PIXEL_SWIZZLE_BR_U8_H

#include <stdint.h>

/* Keep the two byte accesses distinct even when the loop is vectorizable. */
static inline void kp_swap_br_pairs(volatile uint8_t *p, uint64_t n)
{
    for (uint64_t i = 0; i < n; i += 4) {
        uint8_t b = p[i];
        uint8_t r = p[i + 2];
        p[i] = r;
        p[i + 2] = b;
    }
}

#ifdef __ARM_NEON
#include <arm_neon.h>

/* The source must permit writing every byte of each 16-byte block.
 * A partial block anywhere makes the entire call a no-op. */
static inline void kp_swap_br_blocks16(uint8_t *p, int64_t n)
{
    if (n <= 0 || (n & 15) != 0) {
        return;
    }
    static const uint8_t order[16] = {
        2, 1, 0, 3, 6, 5, 4, 7, 10, 9, 8, 11, 14, 13, 12, 15
    };
    const uint8x16_t idx = vld1q_u8(order);
    uint64_t end = (uint64_t)n;
    uint64_t groups = end & ~UINT64_C(63);
    uint64_t i = 0;
#pragma clang loop unroll(disable)
    for (; i < groups; i += 64) {
        uint8x16_t a = vld1q_u8(p + i);
        uint8x16_t b = vld1q_u8(p + i + 16);
        uint8x16_t c = vld1q_u8(p + i + 32);
        uint8x16_t d = vld1q_u8(p + i + 48);
        vst1q_u8(p + i, vqtbl1q_u8(a, idx));
        vst1q_u8(p + i + 16, vqtbl1q_u8(b, idx));
        vst1q_u8(p + i + 32, vqtbl1q_u8(c, idx));
        vst1q_u8(p + i + 48, vqtbl1q_u8(d, idx));
    }
    /* At most three vectors remain. Load disjoint pairs before either store. */
    if (end & 32) {
        uint8x16_t a = vld1q_u8(p + i);
        uint8x16_t b = vld1q_u8(p + i + 16);
        vst1q_u8(p + i, vqtbl1q_u8(a, idx));
        vst1q_u8(p + i + 16, vqtbl1q_u8(b, idx));
        i += 32;
    }
    if (end & 16) {
        vst1q_u8(p + i, vqtbl1q_u8(vld1q_u8(p + i), idx));
    }
}
#endif
#endif
