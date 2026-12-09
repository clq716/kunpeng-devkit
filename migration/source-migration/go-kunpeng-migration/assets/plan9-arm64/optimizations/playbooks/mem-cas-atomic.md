# mem-cas-atomic: word-width atomic compare-and-swap

## Semantics contract

Compare-and-swap over one aligned word (32-bit or 64-bit): write the new value
only while the cell still holds the expected old value, and return the
previously stored value on both the success and the failure path. This matches
the Go `sync/atomic` CompareAndSwapUint32/64/Int32/64/Uintptr family and the
x86 baseline `LOCK CMPXCHGQ/CMPXCHGL DX, 0(DI)`, where AX always ends up
holding the loaded value.

Ordering is acquire-release on both paths, sequential consistency for a single
word read-modify-write. Do not weaken it: callers build locks, reference
counts, and lazy publication on this guarantee.

## ARM64 implementation pattern

Two-route dispatch selected at runtime by the ATOMICS (LSE) capability flag:

1. LSE route: a single `CASALD R1, (R0), R2` (32-bit: `CASALW`). R1 enters as
   the expected value and leaves holding the old value; one instruction covers
   load, compare, store, and ordering.
2. Fallback route: an exclusive retry loop.

```
load_store_loop:
        LDAXR   (R0), R3        // exclusive load, acquire
        CMP     R1, R3          // expected vs loaded
        BNE     ok              // mismatch: no write, return old R3
        STLXR   R2, (R0), R4    // exclusive store attempt
        CBNZ    R4, load_store_loop
ok:
        // R3 holds the previous value; failure exit clears the monitor
```

On the mismatch exit, clear the exclusive monitor (`CLREX`) so no stale
exclusive state survives into later unrelated code. The same skeleton serves
every word width; only the instruction width suffix (W/D) and the alignment
constant differ, so keep one parameterized kernel or primitive set instead of
per-width copies.

Compiler path: `__atomic_compare_exchange_n` with sequential-consistency
ordering emits this exact shape inline on aarch64 when outline atomics are
disabled. Keep the kernel freestanding and let the compiler own the loop.

## Hazards and anti-patterns

- x86 tolerates unaligned `LOCK CMPXCHG`; ARM64 exclusive accesses fault on
  unaligned addresses. The contract requires natural 4/8-byte alignment, and
  ports from amd64 must verify alignment instead of relying on x86 behavior.
- Never insert a memory access between the exclusive load and the exclusive
  store, and never hoist the load out of the retry loop. Each retry must
  re-read the cell; the monitor may reject a store because another core wrote
  anywhere in the monitored region, which is a spurious failure to retry, not
  a semantic mismatch.
- Do not fall back to a plain load-compare-store when an atomic is required:
  that reopens the lost-update race between load and store.
- Hand-written Plan 9 stubs around atomics: `NOSPLIT|NOFRAME` with a zero
  frame is valid only when the body uses caller-save registers only (DI, AX,
  DX on amd64). A stub that parks a value in BP must declare a nonzero frame
  so BP is saved, otherwise `go vet` reports the frame pointer clobbered
  before saving. Annotating such stubs `NOSPLIT` was attempted and fully
  rolled back upstream; keep frame declarations conservative.
- No SIMD or SVE tier exists or is allowed for single-word atomic RMW:
  vector lanes provide no atomic load/store pair, and widening the loop body
  increases the window for monitor eviction. Word atomics stay scalar-only.
- CAS closes lost updates but not ABA reuse. If a concurrent writer can
  change the cell A to B and back to A, add a version tag or epoch beside the
  value; do not solve it with a second CAS.

## Routing scope

Match the `compareAndSwapUint32/64`, `compareAndSwapInt32/64`,
`compareAndSwapUintptr` naming family and short `cas*width` spellings.
Exclude pointer-shaped CAS (`compareAndSwapPointer`, interface and generic
cell variants): they carry GC write-barrier obligations and stay pure Go.
Double-word forms (`CMPXCHG8B/16B`) are a separate open problem and must not
be routed here. Names containing `cast` or `case` are excluded so pair tokens
cannot capture unrelated helpers.

## Test focus

Differential oracle: the pure Go fallback. Exercise success writes, failure
returns the old value without writing, old equal to new, boundary values
(0 and all ones), both alignments, retry under a concurrent neighbor-word
writer, and monitor cleanup on the abandoned path.
