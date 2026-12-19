/* SPDX-License-Identifier: MulanPSL-2.0 */
#ifndef KP_ATOMIC_CAS_OLD_H
#define KP_ATOMIC_CAS_OLD_H
#include "mem_ops.h"

/* addr must be naturally aligned. Single-call wrapper over the strong
   sequentially-consistent kp_cas_* primitive; the returned value is the
   previously stored word on both the success and the failure path and
   memory is never read a second time. */
static inline uint32_t kp_return_cas_u32(uint32_t *addr, uint32_t old, uint32_t val) {
    return kp_cas_u32(addr, old, val);
}

static inline uint64_t kp_return_cas_u64(uint64_t *addr, uint64_t old, uint64_t val) {
    return kp_cas_u64(addr, old, val);
}

#endif
