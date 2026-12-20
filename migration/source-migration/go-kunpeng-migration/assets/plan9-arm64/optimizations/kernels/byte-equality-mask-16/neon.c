/* SPDX-License-Identifier: MulanPSL-2.0 */
#include "simd_scan_ops.h"

uint16_t kp_byte_equality_mask_16(const int8_t *p, int8_t key) {
    uint8x16_t bytes = vreinterpretq_u8_s8(vld1q_s8(p));
    // The primitive leaves bits 16..31 clear. ABI0 stores a single halfword.
    return (uint16_t)kp_eqmask_u8x16_neon(bytes, vdupq_n_u8((uint8_t)key));
}
