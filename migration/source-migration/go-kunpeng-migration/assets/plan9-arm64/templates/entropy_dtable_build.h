/* Entropy distribution/decode-table builder skeleton (asm2arm_tool).
 * Separates NEON/SVE constant fill from scalar stride symbol distribution.
 * SPDX-License-Identifier: MulanPSL-2.0
 */
#ifndef KUNPENG_TEMPLATE_ENTROPY_DTABLE_BUILD_H
#define KUNPENG_TEMPLATE_ENTROPY_DTABLE_BUILD_H

#include <stdint.h>
#if defined(__ARM_NEON)
#include <arm_neon.h>
#endif

static inline void kp_entropy_dtable_seed_u32(uint32_t *tbl, int64_t table_size, uint32_t base_val) {
    int64_t i = 0;
#if defined(__ARM_NEON)
    uint32x4_t vb = vdupq_n_u32(base_val);
    for (; i + 16 <= table_size; i += 16) {
        vst1q_u32(tbl + i, vb);
        vst1q_u32(tbl + i + 4, vb);
        vst1q_u32(tbl + i + 8, vb);
        vst1q_u32(tbl + i + 12, vb);
    }
    for (; i + 4 <= table_size; i += 4) {
        vst1q_u32(tbl + i, vb);
    }
#endif
    for (; i < table_size; i++) {
        tbl[i] = base_val;
    }
}

/* Spread `count` occurrences across power-of-two table using masked stride `step`. */
static inline uint32_t kp_entropy_dtable_spread_u32(
    uint32_t *tbl, uint32_t table_mask, uint32_t step,
    uint32_t pos, uint32_t entry_val, int32_t count
) {
    int32_t k = 0;
    for (; k + 4 <= count; k += 4) {
        uint32_t p0 = pos; pos = (pos + step) & table_mask;
        uint32_t p1 = pos; pos = (pos + step) & table_mask;
        uint32_t p2 = pos; pos = (pos + step) & table_mask;
        uint32_t p3 = pos; pos = (pos + step) & table_mask;
        tbl[p0] = entry_val;
        tbl[p1] = entry_val;
        tbl[p2] = entry_val;
        tbl[p3] = entry_val;
    }
    for (; k < count; k++) {
        tbl[pos] = entry_val;
        pos = (pos + step) & table_mask;
    }
    return pos;
}

#endif /* KUNPENG_TEMPLATE_ENTROPY_DTABLE_BUILD_H */
