# mem-and-atomic: word-width atomic bitwise AND (fetch-and)

## Semantics contract

Atomic AND over one aligned word (32-bit or 64-bit): clear every bit set in
the mask, leave all other bits untouched, and return the previously stored
value (fetch-and semantics). This matches the Go atomic word-AND family
(`AndUint64(addr *uint64, val uint64)`-shaped helpers) and the x86 baseline
`LOCK ANDQ/ANDL AX, 0(BX)`.

Ordering is acquire-release, sequential consistency for a single word
read-modify-write. The x86 LOCK prefix and the ARM64 LDAXR/STLXR pair (and
every LSE `AL` variant) all carry this ordering. Do not weaken it: callers
build flag clearing, mask updates, and lazy teardown on this guarantee.
An asm source whose signature returns nothing is a caller convention; the
RMW still computes the old value, so the C contract returns it as a superset.

## ARM64 implementation pattern

Two-route dispatch selected at runtime by the ATOMICS (LSE) capability flag:

1. LSE route: invert the mask, then one instruction does the whole RMW.
   ARM64 LSE has no atomic-AND instruction; `LDCLR` performs
   `mem = mem & ~Rn`, so `MVN R1, R2` first and `LDCLRALD R2, (R0), R3`
   (32-bit: `LDCLRALW`) yields `mem &= mask`. R3 returns the old value.
2. Fallback route: an exclusive retry loop.

```
load_store_loop:
        LDAXR   (R0), R2        // exclusive load, acquire
        AND     R1, R2          // R2 = old & mask (the new value)
        STLXR   R2, (R0), R3    // exclusive store attempt
        CBNZ    R3, load_store_loop
        // R2 = new value at loop exit; a fetch-and caller needing the old
        // value must save it before the AND (the LSE route returns it in R3)
```

On any abandoned exit, clear the exclusive monitor (`CLREX`) so no stale
exclusive state survives into later unrelated code. One parameterized
kernel or primitive set must serve every word width (only the W/D suffix,
the ANDW instruction, and the alignment constant differ); per-width copies
are forbidden.

Compiler path: `__atomic_fetch_and(cell, mask, __ATOMIC_SEQ_CST)` emits this
exact shape inline on aarch64 when outline atomics are disabled. Keep the
kernel freestanding and let the compiler own the loop and the LSE lowering.

## Hazards and anti-patterns

- The mask complement is the top porting trap: skipping `MVN` before an
  LSE `LDCLR`-based lowering clears exactly the wrong bits and flips the
  operation into `mem &= ~mask`. Differential tests must include a mask
  that distinguishes AND from AND-NOT (mixed 0/1 pattern).
- x86 tolerates unaligned `LOCK AND`; ARM64 exclusive accesses fault on
  unaligned addresses. The contract requires natural 4/8-byte alignment,
  and ports from amd64 must verify alignment instead of relying on x86
  behavior.
- Never insert a memory access between the exclusive load and the exclusive
  store, and never hoist the load out of the retry loop. Each retry must
  re-read the cell; a monitor rejection from another core's write is a
  spurious failure to retry, not a semantic mismatch.
- Do not fall back to a plain load-AND-store when an atomic is required:
  that reopens the lost-update race. Vector lanes have no atomic pair, so
  there is no SIMD/SVE tier for this operator.
- Hand-written Plan 9 stubs around atomics: `NOSPLIT|NOFRAME` with a zero
  frame is valid only when the body uses caller-save registers only (BX, AX
  on amd64). A stub that parks a value in BP must declare a nonzero frame,
  otherwise `go vet` reports the frame pointer clobbered before saving. A
  blanket NOSPLIT annotation change on these stubs was attempted and fully
  rolled back upstream; keep frame declarations conservative and re-run
  vet on any annotation edit.
- Atomic AND and atomic CAS are different operators. Do not build
  clear-bit-flip loops from CAS here, and never let AND-style names route
  to the CAS operator or vice versa.
- Do not hand-roll fused composite helpers (increment-unless-zero,
  decrement-unless-one style) on top of these word atomics: an upstream
  cleanup removed two such fused helpers after isolated benchmarks stopped
  justifying the doubled contract surface. Express them with plain word
  atomics.

## Routing scope

Match the `andUint64/andUint32` helper family plus `fetch-and`-style RMW
names. Matching uses compound stems only (`fetchand`, `atomicand`,
`atomicfetchand`, `andand`, `bitand` paired with a width token); a bare
`and` token or a bare `["and", width]` pair is forbidden because the word
`and` appears inside `CompareAndSwap*` names and inside ordinary words
(`rand`, `band`, `thousand`, `operand`). The width-paired stems also
complete inside `fetch-and-add/or/xor/sub/not` spellings, so those operation
words are excluded and stay with their own operators. CAS stems (`cas`,
`compareandswap`, `cmpxchg`, `swap`, `exchange`) are excluded on both sides
so the two atomic operators cannot hijack each other.

## Test focus

Differential oracle: the pure Go fallback. Exercise mask-clears-only-target
bits, old-value return, mask 0 (clear whole word) and all ones (read-only
no-op), boundary values, both alignments, unaligned-address fault on ARM64,
retry under a concurrent neighbor-word writer, monitor cleanup on the
abandoned path, and idempotence of applying the same mask twice.
