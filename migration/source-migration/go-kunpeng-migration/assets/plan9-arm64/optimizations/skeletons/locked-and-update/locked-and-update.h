/* SPDX-License-Identifier: MulanPSL-2.0 */
#ifndef KP_LOCKED_AND_UPDATE_H
#define KP_LOCKED_AND_UPDATE_H
#include "mem_ops.h"

static inline void kp_update_and_u8(uint8_t *addr, uint8_t value) {
    (void)kp_and_u8(addr, value);
}

static inline void kp_update_and_u32(uint32_t *addr, uint32_t value) {
    (void)kp_and_u32(addr, value);
}

static inline void kp_update_and_u64(uint64_t *addr, uint64_t value) {
    (void)kp_and_u64(addr, value);
}

#endif
