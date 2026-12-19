#ifndef KP_ARRAY_XOR3_H
#define KP_ARRAY_XOR3_H

#include <arm_neon.h>

/* Aliases may span multiple groups. Each group must observe all previous writes. */
static inline void kp_array_xor3(uint8_t *dst, const uint8_t *x, const uint8_t *y,
                                 const uint8_t *z, int update)
{
#pragma clang loop unroll_count(4)
    for (unsigned i = 0; i < 128 * sizeof(uint64_t); i += 16) {
        uint8x16_t left = veorq_u8(vld1q_u8(x + i), vld1q_u8(y + i));
        uint8x16_t right = vld1q_u8(z + i);
        if (update) {
            right = veorq_u8(right, vld1q_u8(dst + i));
        }
        vst1q_u8(dst + i, veorq_u8(left, right));
    }
}

#endif
