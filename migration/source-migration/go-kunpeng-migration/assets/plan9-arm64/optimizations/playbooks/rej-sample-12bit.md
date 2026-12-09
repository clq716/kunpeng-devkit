# rej-sample-12bit: rejection-uniform sampling of 12-bit coefficients into [0, q)

## When to use

The source function expands a uniform byte stream into field coefficients by
reading packed little-endian 12-bit fields and rejecting every field not
below the modulus q. Names in the wild are rej-uniform spellings such as
rejUniform, rejUniformAMD64, rejUniformARM64 and rejUniformGeneric, with a Go
shape `func rejUniform(buf []byte, a *coeffArray, j int) int`. The output
array is a private ring/coefficient type at the source, so the kernel
parameterizes it as (out []uint16, start int); the source layout stays
outside. Distinct sibling samplers are NOT covered: eta-range nibble
samplers (rejEta spellings, 4-bit fields) and center-binomial samplers (cbd
spellings) have different field widths and accept rules and must stage their
own ids; byteEncode/byteDecode/compress own the packing direction. Claimed
stems are only the rej-uniform words, mutually exclusive with those.

## Semantics

Per 3-byte group, two candidates, little-endian, 12 bits each:

- d1 = LE16(buf[i+0], buf[i+1]) & 0xFFF (stream bits 12i .. 12i+11)
- d2 = LE16(buf[i+1], buf[i+2]) >> 4    (stream bits 12i+12 .. 12i+23)

Accept rule is one unsigned compare, candidate < q. Canonical instance:
q = 3329 on a 12-bit stream. q = 0 accepts nothing, q > 4095 accepts every
12-bit field. Both candidates of a group share the middle byte; decode both
before any store so a store never corrupts the pending candidate. Bytes past
3*floor(buflen/3) carry no candidate. Returns the accepted count appended at
start; order preserved, no holes in the written prefix.

Stop conditions, checked around every store: input groups exhausted and
output full. When the output fills after the first candidate of a group the
second is skipped, exactly like the pure-Go oracle.

Fast path: with exactly 24 input bytes and room for all 16 block candidates
(start <= outlen - 16), decode the 8 groups straight-line with the capacity
pre-checked once; per-candidate rejection tests stay, capacity tests drop
out. Any other shape takes the bounds-checked loop with identical results.

## C entry point (c2plan9 slice expansion)

`int64_t RejSample12BitScalar(uint16_t *out, int64_t outlen, int64_t start, const uint8_t *buf, int64_t buflen, uint16_t q)`

Negative start clamps to 0; start >= outlen accepts nothing; negative buflen
is treated as 0. out and buf must not overlap. Reads never pass
3*floor(buflen/3) bytes, writes never pass out + start + accepted - 1, so a
guard page behind either buffer is safe. No large temporaries exist: the
ported Plan 9 body keeps frame $0 inside the 512-byte NOSPLIT budget.

Not constant-time: the accepted count and the store pattern depend on the
stream. That is inherent to rejection sampling; callers feed public
pseudorandom expansion output only, and the source implementation uses the
same data-dependent branches.

## Extraction idioms (isa-mapping G01)

- amd64: two MOVBLZX zero-extending loads, SHLQ $8 / ORQ to join the halves,
  then ANDQ $0xFFF (phase 0) or SHRQ $4 (phase 12) per candidate; the
  24-byte block loads MOVL 4-byte windows and splits two adjacent candidates
  with ANDQ $0xFFF plus SHRQ $12, overlapping one byte across groups.
- arm64: load a 64-bit window, take lsb-multiples-of-12 fields with a UBFX
  ladder, splice the field crossing the 64-bit boundary with EXTR plus AND
  $0xFFF, then continue on the next window with non-zero-lsb UBFX reads.

The two candidates of one group must both derive from the same memory
window; loading each candidate separately invites a stale-window typo.

## Loop skeleton (isa-mapping G02)

Entry pre-checks both stop dimensions, then per candidate: unsigned reject
compare (amd64 JAE, arm64 BHS, same unsigned sense), 16-bit store with
scaled index, and the output-full re-check between the two candidates of a
group. The block-entry eligibility test reserves capacity for the whole
block in one compare (start + 16 <= cap; 240 against a 256 ring) and falls
back to the checked loop otherwise; both paths must agree.

## Hazards distilled from the upstream history

- An FEAT_RDM instruction (SQRDMLAH) in a sibling kernel trapped SIGILL on
  ARMv8.0 cores (Cortex-A53/A57/A72/A73 class); gate architecture extensions
  with runtime dispatch.
- A hand-encoded literal-WORD NEON opcode (one wrong VADDV encoding) took a
  fix commit and then a full rollback; never hand-encode vector opcodes as
  WORD constants, and the rolled-back rewrite path stays rolled back.
- Doubling the candidates per iteration without rescaling the loop trip
  count shipped a bug (32 iterations left in place of 16); recompute trip
  counts when the per-iteration shape changes.
- A VDUP into a live NEON register required a reallocation (V24 to V26) in a
  decode kernel; register allocation across rewritten loop shapes needs an
  explicit liveness pass.

## Verification

Differential oracle: the pure-Go three-byte-group loop above. Cover at
minimum: buflen 0 / 3 / 21 / 24, start 0 / cap / beyond cap / negative,
q-1 accepted and q rejected at the boundary, q = 0, q > 4095, all-0xFF
input (nothing accepted), all-zero input (everything accepted until cap),
output filling mid-group, the block boundary at start = outlen - 16 and one
past it, and unaligned input.
