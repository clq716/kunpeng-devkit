/* SPDX-License-Identifier: MulanPSL-2.0 */
#ifndef KP_ATOMIC_ADD_SIGNED_H
#define KP_ATOMIC_ADD_SIGNED_H
#include "mem_ops.h"

/* addr must be naturally aligned. Exactly one call to the sequentially
   consistent kp_fetch_add_uN primitive; the new value is recovered from
   the returned old value by unsigned modular addition and memory is never
   read a second time. The returned bit pattern equals the post-add *addr;
   reinterpret it as intN_t where a signed view is needed. */
static inline uint32_t kp_add_signed_u32(uint32_t *addr, int32_t delta) {
    return kp_fetch_add_u32(addr, (uint32_t)delta) + (uint32_t)delta;
}

static inline uint64_t kp_add_signed_u64(uint64_t *addr, int64_t delta) {
    return kp_fetch_add_u64(addr, (uint64_t)delta) + (uint64_t)delta;
}

#endif
