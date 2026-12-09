/* Freestanding scalar kernel: word-width atomic compare-and-swap.
 * One parameterized design covers both word widths: the acquire-release
 * exclusive load/store skeleton is identical and only the cell width
 * differs. 64-bit is the compiled entry contract; the 32-bit variant is
 * generated from the same macro and is promoted to entry when the 32-bit
 * contract is instantiated (swap which function is non-static, keep this
 * file structure otherwise unchanged).
 * Single-word atomics never vectorize: there is deliberately no SIMD tier,
 * and the exclusive pair must stay retry-only with no other memory access
 * between its load and store halves. clang emits ldaxr/stlxr (plus clrex
 * on the failure exit) inline for aarch64 when outline atomics are off.
 */
#include <stdint.h>

#if defined(__GNUC__) || defined(__clang__)
#define KP_CAS_MAYBE_UNUSED __attribute__((unused))
#else
#define KP_CAS_MAYBE_UNUSED
#endif

#define KP_CAS_DEFINE_WIDTH(width_tag, cell_type)                          \
    static KP_CAS_MAYBE_UNUSED cell_type                                   \
    kp_cas_##width_tag##_impl(cell_type *cell, cell_type oldval,           \
                              cell_type newval) {                          \
        cell_type prev = oldval;                                           \
        __atomic_compare_exchange_n(cell, &prev, newval, 0,                \
                                    __ATOMIC_SEQ_CST, __ATOMIC_SEQ_CST);   \
        return prev;                                                       \
    }

KP_CAS_DEFINE_WIDTH(u32, uint32_t)
KP_CAS_DEFINE_WIDTH(u64, uint64_t)

/* Entry contract: swap a single 64-bit cell only while it still holds
 * oldval, and return the previously stored value on both the success and
 * the failure path. cell must reference a naturally 8-byte aligned word:
 * ARM64 exclusive accesses fault on unaligned addresses where x86 tolerated
 * unaligned LOCK CMPXCHG. The compiler lowers this to a bounded exclusive
 * retry loop; contention is resolved by re-reading the cell each iteration,
 * never by hoisting the load or widening the loop body.
 */
uint64_t kp_cas_u64_cell(uint64_t *cell, uint64_t oldval, uint64_t newval) {
    return kp_cas_u64_impl(cell, oldval, newval);
}
