/* SPDX-License-Identifier: MulanPSL-2.0 */
#ifndef KP_ATOMIC_CAS_BOOL_H
#define KP_ATOMIC_CAS_BOOL_H
#include "mem_ops.h"

/* addr must be naturally aligned. Single-call wrapper over the strong
   sequentially-consistent kp_cas_* primitive; success is derived by
   comparing the single returned word with old, never by re-reading
   *addr. */
static inline _Bool kp_success_cas_u32(uint32_t *addr, uint32_t old, uint32_t val) {
    return kp_cas_u32(addr, old, val) == old;
}

static inline _Bool kp_success_cas_u64(uint64_t *addr, uint64_t old, uint64_t val) {
    return kp_cas_u64(addr, old, val) == old;
}

#endif
