/* SPDX-License-Identifier: MulanPSL-2.0 */
#ifndef KP_PLAIN_WORD_READ_H
#define KP_PLAIN_WORD_READ_H
#include <stdint.h>

/* A naturally aligned ordinary word. Retain ordering for callers that
   require it even though the source load alone cannot prove such use. */
static inline uint32_t kp_read_u32(uint32_t *addr) {
    return __atomic_load_n(addr, __ATOMIC_SEQ_CST);
}

static inline uint64_t kp_read_u64(uint64_t *addr) {
    return __atomic_load_n(addr, __ATOMIC_SEQ_CST);
}

static inline void *kp_read_pointer(void **addr) {
    return __atomic_load_n(addr, __ATOMIC_SEQ_CST);
}

static inline uintptr_t kp_read_word(uintptr_t *addr) {
    return __atomic_load_n(addr, __ATOMIC_SEQ_CST);
}
#endif
