/* Freestanding scalar kernel: word-width atomic bitwise AND (fetch-and).
 * One parameterized design covers both word widths: the acquire-release
 * exclusive read-modify-write skeleton is identical and only the cell width
 * differs. 64-bit is the compiled entry contract; the 32-bit variant is
 * generated from the same macro and is promoted to entry when the 32-bit
 * contract is instantiated (swap which function is non-static, keep this
 * file structure otherwise unchanged).
 * Single-word atomics never vectorize: there is deliberately no SIMD tier,
 * and the exclusive pair must stay retry-only with no other memory access
 * between its load and store halves. clang emits ldaxr/and/stlxr (plus clrex
 * on the abandoned exit) inline for aarch64 when outline atomics are off;
 * armv8.1-a LSE targets lower the same builtin to MVN + LDCLRAL{W,D}.
 */
#include <stdint.h>

#if defined(__GNUC__) || defined(__clang__)
#define KP_AND_MAYBE_UNUSED __attribute__((unused))
#else
#define KP_AND_MAYBE_UNUSED
#endif

#define KP_AND_DEFINE_WIDTH(width_tag, cell_type)                          \
    static KP_AND_MAYBE_UNUSED cell_type                                   \
    kp_and_##width_tag##_impl(cell_type *cell, cell_type mask) {           \
        return __atomic_fetch_and(cell, mask, __ATOMIC_SEQ_CST);           \
    }

KP_AND_DEFINE_WIDTH(u32, uint32_t)
KP_AND_DEFINE_WIDTH(u64, uint64_t)

/* Entry contract: clear every bit set in mask inside one 64-bit cell while
 * leaving all other bits untouched, and return the previously stored value.
 * cell must reference a naturally 8-byte aligned word: ARM64 exclusive
 * accesses fault on unaligned addresses where x86 tolerated unaligned LOCK
 * AND. On armv8.1-a this lowers to MVN + LDCLRALD; dropping the complement
 * inverts the operation into an atomic bit-clear of the raw mask. Baseline
 * armv8-a lowers to an exclusive retry loop that re-reads the cell on every
 * iteration; contention is resolved by retrying, never by hoisting the load
 * or widening the loop body.
 */
uint64_t kp_and_u64_cell(uint64_t *cell, uint64_t mask) {
    return kp_and_u64_impl(cell, mask);
}
