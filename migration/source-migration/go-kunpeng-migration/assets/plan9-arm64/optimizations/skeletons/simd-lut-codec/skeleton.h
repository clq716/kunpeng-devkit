/* Large-LUT codec transform skeleton (replaces x86 PSHUFB/VPSHUFB chains via vqtbl2/4q).
 * Performs 64-byte table mapping + validation (e.g. Base64/Hex/UTF-8 nibble decode).
 * SPDX-License-Identifier: MulanPSL-2.0
 */
#ifndef KUNPENG_TEMPLATE_SIMD_LUT_CODEC_H
#define KUNPENG_TEMPLATE_SIMD_LUT_CODEC_H

#include <stdint.h>
#include "codec_ops.h"
#include "simd_scan_ops.h"

/* Transform n input bytes using 64-byte LUT mapping + max valid input check.
 * Returns n on valid transform, or -1 if any byte mapped outside valid table (< 0x80 sentinel).
 */
static inline int64_t kp_lut_codec64(
    uint8_t *dst, const uint8_t *src, int64_t n, const uint8_t lut64[64]
) {
    int64_t i = 0;
#if defined(__ARM_NEON)
    uint8x16x4_t tbl = {{
        vld1q_u8(lut64),
        vld1q_u8(lut64 + 16),
        vld1q_u8(lut64 + 32),
        vld1q_u8(lut64 + 48),
    }};
    uint8x16_t invalid_acc = vdupq_n_u8(0);
    for (; i + 16 <= n; i += 16) {
        uint8x16_t v = vld1q_u8(src + i);
        uint8x16_t mapped = kp_tbl64_neon(tbl, v);
        invalid_acc = vorrq_u8(invalid_acc, mapped);
        vst1q_u8(dst + i, mapped);
    }
    /* High bit marks out-of-range/sentinel table entries without checking inside hot loop. */
    if (vmaxvq_u8(invalid_acc) >= 0x80u) {
        for (int64_t k = 0; k < i; k++) {
            if (dst[k] >= 0x80u) return -1;
        }
    }
#endif
    for (; i < n; i++) {
        uint8_t b = src[i];
        if (b >= 64u) return -1;
        uint8_t mv = lut64[b];
        if (mv >= 0x80u) return -1;
        dst[i] = mv;
    }
    return n;
}

#endif /* KUNPENG_TEMPLATE_SIMD_LUT_CODEC_H */
