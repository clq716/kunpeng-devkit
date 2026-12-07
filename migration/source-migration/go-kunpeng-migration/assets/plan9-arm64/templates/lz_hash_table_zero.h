/* Size-tiered hash-table selection and 64B NEON/SVE entry zeroing skeleton (asm2arm_tool).
 * Prevents small-block encoders from paying large-table clear latency on every block call.
 * SPDX-License-Identifier: MulanPSL-2.0
 */
#ifndef KUNPENG_TEMPLATE_LZ_HASH_TABLE_ZERO_H
#define KUNPENG_TEMPLATE_LZ_HASH_TABLE_ZERO_H

#include <stdint.h>
#include "match_ops.h"

static inline __attribute__((always_inline)) void kp_lz_hash_zero_tiered(
    uint32_t *small_tbl, int64_t small_cnt,
    uint32_t *large_tbl, int64_t large_cnt,
    int64_t src_len, int64_t small_cutoff
) {
    uint32_t *active = (src_len <= small_cutoff) ? small_tbl : large_tbl;
    int64_t cnt = (src_len <= small_cutoff) ? small_cnt : large_cnt;
#if defined(__ARM_FEATURE_SVE)
    kp_zero_table_u32_sve(active, cnt);
#elif defined(__ARM_NEON)
    kp_zero_table_u32_neon(active, cnt);
#else
    kp_zero_table_u32_scalar(active, cnt);
#endif
}

#endif /* KUNPENG_TEMPLATE_LZ_HASH_TABLE_ZERO_H */
