# mem-or-atomic: word-width atomic bitwise OR (fetch-or)

## Semantics contract

Atomic OR over one aligned word (32-bit or 64-bit): set every bit in the
operand, leave all other bits untouched, and return the previously stored
value (fetch-or semantics). This matches the Go atomic word-OR family
(`OrUint32(addr *uint32, val uint32)`-shaped helpers) and the x86 baseline
`LOCK ORQ/ORL AX, 0(BX)`.

Ordering is acquire-release, sequential consistency for a single word
read-modify-write: the x86 LOCK prefix, the ARM64 LDAXR/STLXR pair, and
every LSE `AL` variant all carry it. Upstream once documented this family
as unordered and later redocumented it as acquire-release; keep the
guarantee, callers build flag setting and lazy publication on it. An asm
signature without a return slot is a caller convention; the RMW still
computes the old value, so the C contract returns it as a superset.

## ARM64 implementation pattern

Two routes selected at runtime by the ATOMICS (LSE) capability flag:

1. LSE route: one instruction on the raw operand. `LDORALW R1, (R0), R2`
   (Go assembler mnemonic for the ARMv8.1 atomic set instruction
   LDSETALW; 64-bit: `LDORALD`) performs `mem = mem | R1` and returns the
   old value in R2. Unlike the AND family there is no complement step.
2. Fallback route: an exclusive retry loop.

```
load_store_loop:
        LDAXRW  (R0), R2        // exclusive load, acquire
        ORRW    R1, R2          // R2 = old | val (the new value)
        STLXRW  R2, (R0), R3    // exclusive store attempt
        CBNZ    R3, load_store_loop
        // R2 = new value at exit; a caller needing the old value must save
        // it before the ORR (the LSE route returns it in R2)
```

On any abandoned exit, clear the exclusive monitor (`CLREX`). One
parameterized kernel or primitive set must serve every word width (only
the W/D suffix, the ORRW instruction, and the alignment constant differ);
per-width copies are forbidden. `__atomic_fetch_or(cell, val,
__ATOMIC_SEQ_CST)` emits this exact shape inline on aarch64 when outline
atomics are disabled; keep the kernel freestanding and let the compiler
own the loop and LSE lowering.

## Hazards and anti-patterns

- The complement trap is inverted for OR: the AND family needs `MVN`
  before LDCLR, but carrying that MVN (or an ORN form) into the OR route
  computes `mem |= ~val` and corrupts every unmasked bit; differential
  tests must include a mixed 0/1 operand separating the two.
- x86 tolerates unaligned `LOCK OR`; ARM64 exclusive accesses fault on
  unaligned addresses, so the contract requires natural 4/8-byte alignment
  and amd64 ports must verify it instead of relying on x86 behavior.
- Never insert a memory access between the exclusive load and the
  exclusive store, and never hoist the load out of the retry loop; each
  retry re-reads the cell, and a monitor rejection is a spurious failure
  to retry, not a semantic mismatch.
- Do not fall back to a plain load-OR-store when an atomic is required:
  that reopens the lost-update race. Vector lanes have no atomic pair:
  no SIMD/SVE tier exists for this operator.
- Hand-written Plan 9 stubs around atomics: `NOSPLIT|NOFRAME` with a zero
  frame is valid only when the body uses caller-save registers only (BX,
  AX on amd64). A stub that parks a value in BP must declare a nonzero
  frame, otherwise `go vet` reports the frame pointer clobbered before
  saving. A blanket NOSPLIT annotation change on these stubs was rolled
  back upstream; keep frame declarations conservative and re-run vet on
  any annotation edit.
- Atomic OR, atomic AND, and atomic CAS are different operators. Do not
  build clear-bit logic or compare-exchange loops from OR here, and never
  let OR-style names route to the AND or CAS operators or vice versa.
- Do not hand-roll fused composite helpers (increment-unless-zero,
  decrement-unless-one style) on these word atomics: an upstream cleanup
  removed two such helpers over their doubled contract surface.

## Routing scope

Match the `orUint32/orUint64` helper family plus `fetch-or`-style RMW
names. Matching uses compound stems only (`fetchor`, `atomicor`,
`atomicfetchor`, `compoundor`, `bitor` paired with a width token); a bare
`or` token or a bare `["or", width]` pair is forbidden because `or` hides
inside ordinary words (`order`, `priority`, `monitor`, `prior`,
`senior`). The full `oruint64/oruint32/oruintptr` spellings are matched
with prefix guards against those words. The width-paired stems also
complete inside `fetch-and-add/or/xor` spellings, so those operation words
are excluded and stay with their own operators: `fetchor` is this
operator, `fetchand` belongs to the AND operator, `fetchadd` to the
additive family, `fetchxor` to the XOR asset. CAS stems (`cas`,
`compareandswap`, `cmpxchg`, `swap`, `exchange`) are excluded on both
sides so the three atomic operators cannot hijack each other.

## Test focus

Differential oracle: the pure Go fallback. Exercise set-only-target bits,
old-value return, operand 0 (read-only no-op) and all ones (set whole
word), both alignments, unaligned-address fault on ARM64, retry under a
concurrent neighbor-word writer, monitor cleanup on the abandoned path,
raw-operand LSE correctness against the complemented variant, and
idempotence of applying the same operand twice.
