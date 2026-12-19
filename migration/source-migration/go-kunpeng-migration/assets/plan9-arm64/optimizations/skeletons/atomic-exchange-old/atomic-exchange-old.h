/* SPDX-License-Identifier: MulanPSL-2.0 */
#ifndef KP_ATOMIC_EXCHANGE_OLD_H
#define KP_ATOMIC_EXCHANGE_OLD_H
#include "mem_ops.h"

/* addr must be naturally aligned. Single-call wrapper over the
   sequentially-consistent kp_exchange_* primitive; the returned old
   value is the pre-write value of *addr and memory is never read a
   second time. */
static inline uint8_t kp_return_exchange_u8(uint8_t *addr, uint8_t value) {
    return kp_exchange_u8(addr, value);
}

static inline uint32_t kp_return_exchange_u32(uint32_t *addr, uint32_t value) {
    return kp_exchange_u32(addr, value);
}

static inline uint64_t kp_return_exchange_u64(uint64_t *addr, uint64_t value) {
    return kp_exchange_u64(addr, value);
}

#endif
