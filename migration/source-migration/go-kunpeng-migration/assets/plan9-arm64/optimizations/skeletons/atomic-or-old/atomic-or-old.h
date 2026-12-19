/* SPDX-License-Identifier: MulanPSL-2.0 */
#ifndef KP_ATOMIC_OR_OLD_H
#define KP_ATOMIC_OR_OLD_H
#include "mem_ops.h"

/* addr must be naturally aligned. Exactly one call to the sequentially
   consistent kp_or_uN primitive; the primitive itself returns the value
   stored before this update and memory is never read a second time. */
static inline uint32_t kp_return_or_u32(uint32_t *addr, uint32_t val) {
    return kp_or_u32(addr, val);
}

static inline uint64_t kp_return_or_u64(uint64_t *addr, uint64_t val) {
    return kp_or_u64(addr, val);
}

#endif
