/* SPDX-License-Identifier: MulanPSL-2.0 */
#ifndef KP_ATOMIC_EXCHANGE_STORE_H
#define KP_ATOMIC_EXCHANGE_STORE_H
#include "mem_ops.h"

/* addr must be naturally aligned. Single-call wrapper over the
   sequentially-consistent kp_exchange_* primitive. Keep the read in
   a real register even when Go discards the result. The empty asm is
   a compiler constraint only, not a hardware fence or another load. */
static inline void kp_store_exchange_u8(uint8_t *addr, uint8_t value) {
    uint8_t old = kp_exchange_u8(addr, value);
    __asm__ volatile("" : : "r"((uint32_t)old) : "memory");
}

static inline void kp_store_exchange_u32(uint32_t *addr, uint32_t value) {
    uint32_t old = kp_exchange_u32(addr, value);
    __asm__ volatile("" : : "r"(old) : "memory");
}

static inline void kp_store_exchange_u64(uint64_t *addr, uint64_t value) {
    uint64_t old = kp_exchange_u64(addr, value);
    __asm__ volatile("" : : "r"(old) : "memory");
}

#endif
