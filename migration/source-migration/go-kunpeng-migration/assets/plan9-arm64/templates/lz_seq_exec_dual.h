/* Dual-mode LZ sequence execution skeleton (overrun-fast vs bounds-exact).
 *
 * Rules encoded structurally:
 *   1. Do NOT collapse slack-overrun (KP_SEQ_OVERRUN_SLACK=1) and bounds-exact
 *      (KP_SEQ_OVERRUN_SLACK=0) callers into one kernel: overrun uses zero-tail
 *      16B NEON copies (kp_copy_wild16 / kp_match_copy_wild16) without branch overhead.
 *   2. Inline hot literal/disjoint copies; place `static __attribute__((noinline))`
 *      ONLY on the rare small-overlap helper (offset < 16) to avoid HOT_LOOP_CALL/SPILL.
 *
 * SPDX-License-Identifier: MulanPSL-2.0
 */
#ifndef KUNPENG_TEMPLATE_LZ_SEQ_EXEC_DUAL_H
#define KUNPENG_TEMPLATE_LZ_SEQ_EXEC_DUAL_H

#include <stdint.h>
#include "match_ops.h"
#include "bitbuf_ops.h"

#ifndef KP_SEQ_OVERRUN_SLACK
#define KP_SEQ_OVERRUN_SLACK 0
#endif

static void __attribute__((noinline)) kp_seq_cold_small_overlap(
    uint8_t *dst, int64_t offset, int64_t length
) {
    kp_match_copy_exact(dst, offset, length);
}

static inline __attribute__((always_inline)) void kp_seq_copy_literals(
    uint8_t *dst, const uint8_t *src, int64_t len
) {
    if (len <= 0) return;
#if KP_SEQ_OVERRUN_SLACK
    kp_copy_wild16(dst, src, len);
#else
    if (len <= 16) {
        for (int64_t i = 0; i < len; i++) dst[i] = src[i];
        return;
    }
    kp_copy_nonoverlap_neon(dst, src, len);
#endif
}

static inline __attribute__((always_inline)) void kp_seq_copy_match_current(
    uint8_t *dst, int64_t offset, int64_t len, int use_prefetch
) {
    if (len <= 0) return;
    if (use_prefetch && offset >= 16384) {
        kp_prefetch_read(dst - offset);
    }
    if (offset < 16) {
        kp_seq_cold_small_overlap(dst, offset, len);
        return;
    }
#if KP_SEQ_OVERRUN_SLACK
    kp_match_copy_wild16(dst, offset, len);
#else
    const uint8_t *src = dst - offset;
    int64_t i = 0;
#if defined(__ARM_NEON)
    if (offset >= 64) {
        for (; i + 64 <= len; i += 64) {
            uint8x16_t v0 = vld1q_u8(src + i);
            uint8x16_t v1 = vld1q_u8(src + i + 16);
            uint8x16_t v2 = vld1q_u8(src + i + 32);
            uint8x16_t v3 = vld1q_u8(src + i + 48);
            vst1q_u8(dst + i, v0);
            vst1q_u8(dst + i + 16, v1);
            vst1q_u8(dst + i + 32, v2);
            vst1q_u8(dst + i + 48, v3);
        }
    }
    for (; i + 16 <= len; i += 16) {
        vst1q_u8(dst + i, vld1q_u8(src + i));
    }
#endif
    for (; i + 8 <= len; i += 8) {
        uint64_t w;
        __builtin_memcpy(&w, src + i, 8);
        __builtin_memcpy(dst + i, &w, 8);
    }
    for (; i < len; i++) dst[i] = src[i];
#endif
}

#endif /* KUNPENG_TEMPLATE_LZ_SEQ_EXEC_DUAL_H */
