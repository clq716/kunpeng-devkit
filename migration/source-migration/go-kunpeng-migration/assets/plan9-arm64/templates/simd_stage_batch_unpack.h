/* Two-stage batch unpack + SIMD transform skeleton (asm2arm_tool).
 * Stage 1 unpacks packed metadata/bitfields into bounded L1 stack staging buffer (64 items).
 * Stage 2 runs branchless NEON Kogge-Stone prefix-sum or byte-swap over the staged batch.
 * SPDX-License-Identifier: MulanPSL-2.0
 */
#ifndef KUNPENG_TEMPLATE_SIMD_STAGE_BATCH_UNPACK_H
#define KUNPENG_TEMPLATE_SIMD_STAGE_BATCH_UNPACK_H

#include <stdint.h>
#include "codec_ops.h"

/* Unpack 4-bit deltas from nibble-packed src and accumulate running prefix sum into dst.
 * Process count elements (reads (count + 1) / 2 bytes from src4b).
 */
static inline void kp_stage_unpack4_prefix_u32(
    uint32_t *dst, const uint8_t *src4b, int64_t count, uint32_t init
) {
    uint32_t carry = init;
    int64_t i = 0;
#if defined(__ARM_NEON)
    uint32_t stage[16];
    while (i + 16 <= count) {
        uint8x16_t nib = kp_bitunpack_nibble_u8_neon(src4b + (i >> 1));
        uint16x8_t lo16 = vmovl_u8(vget_low_u8(nib));
        uint16x8_t hi16 = vmovl_u8(vget_high_u8(nib));
        vst1q_u32(stage + 0, vmovl_u16(vget_low_u16(lo16)));
        vst1q_u32(stage + 4, vmovl_u16(vget_high_u16(lo16)));
        vst1q_u32(stage + 8, vmovl_u16(vget_low_u16(hi16)));
        vst1q_u32(stage + 12, vmovl_u16(vget_high_u16(hi16)));
        kp_prefix_sum_u32_neon(dst + i, stage, 16, carry);
        carry = dst[i + 15];
        i += 16;
    }
#endif
    for (; i < count; i++) {
        uint8_t b = src4b[i >> 1];
        uint32_t d = (i & 1) ? (uint32_t)(b >> 4) : (uint32_t)(b & 0x0fu);
        carry += d;
        dst[i] = carry;
    }
}

#endif /* KUNPENG_TEMPLATE_SIMD_STAGE_BATCH_UNPACK_H */
