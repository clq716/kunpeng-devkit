/* Freestanding scalar kernel: word-width atomic bitwise OR (fetch-or).
 * One parameterized design covers both word widths: the acquire-release
 * exclusive read-modify-write skeleton is identical and only the cell width
 * differs. 32-bit is the compiled entry contract; the 64-bit variant is
 * generated from the same macro and is promoted to entry when the 64-bit
 * contract is instantiated (swap which function is non-static, keep this
 * file structure otherwise unchanged).
 * Single-word atomics never vectorize: there is deliberately no SIMD tier,
 * and the exclusive pair must stay retry-only with no other memory access
 * between its load and store halves. clang emits ldaxr/orr/stlxr (plus clrex
 * on the abandoned exit) inline for aarch64 when outline atomics are off;
 * armv8.1-a LSE targets lower the same builtin to the single atomic-set
 * instruction LDSETAL{W,D} (Go assembler mnemonic LDORAL{W,D}) applied to
 * the raw operand, which returns the old value. Unlike the AND family there
 * is no MVN complement on this route: MVN + LDSETAL (or ORN) would compute
 * mem |= ~val and corrupt the word.
 */
#include <stdint.h>

#if defined(__GNUC__) || defined(__clang__)
#define KP_OR_MAYBE_UNUSED __attribute__((unused))
#else
#define KP_OR_MAYBE_UNUSED
#endif

#define KP_OR_DEFINE_WIDTH(width_tag, cell_type)                           \
    static KP_OR_MAYBE_UNUSED cell_type                                    \
    kp_or_##width_tag##_impl(cell_type *cell, cell_type val) {             \
        return __atomic_fetch_or(cell, val, __ATOMIC_SEQ_CST);             \
    }

KP_OR_DEFINE_WIDTH(u32, uint32_t)
KP_OR_DEFINE_WIDTH(u64, uint64_t)

/* Entry contract: set every bit in val inside one 32-bit cell while leaving
 * all other bits untouched, and return the previously stored value. cell
 * must reference a naturally 4-byte aligned word: ARM64 exclusive accesses
 * fault on unaligned addresses where x86 tolerated unaligned LOCK OR. On
 * armv8.1-a this lowers to the raw-operand LDSETALW with no complement;
 * adding one inverts the operation into an OR of the complemented mask.
 * Baseline armv8-a lowers to an exclusive retry loop that re-reads the cell
 * on every iteration; contention is resolved by retrying, never by hoisting
 * the load or widening the loop body.
 */
uint32_t kp_or_u32_cell(uint32_t *cell, uint32_t val) {
    return kp_or_u32_impl(cell, val);
}
