/* SPDX-License-Identifier: MulanPSL-2.0 */
#ifndef KP_ATOMIC_ADD_UNSIGNED_H
#define KP_ATOMIC_ADD_UNSIGNED_H
#include "mem_ops.h"

/* addr must be naturally aligned. Exactly one call to the sequentially
   consistent kp_fetch_add_uN primitive; the new value is recovered from
   the returned old value by unsigned modular addition and memory is never
   read a second time. */
static inline uint32_t kp_add_unsigned_u32(uint32_t *addr, uint32_t delta) {
    return kp_fetch_add_u32(addr, delta) + delta;
}

static inline uint64_t kp_add_unsigned_u64(uint64_t *addr, uint64_t delta) {
    return kp_fetch_add_u64(addr, delta) + delta;
}

#endif
