# poly1305-mac-update: streaming block update of the 2^130-5 polynomial MAC

## When to use

The source functions are the per-call update step of a 130-bit polynomial
message authentication code over the prime 2^130 - 5, typically named
`update`, `updateGeneric` or `updateVX` with a Go shape
`func update(state *macState, msg []byte)`. The state is the algorithm's
own limb block: a 3-limb accumulator h plus a 2-limb clamped key r, so the
kernel takes a plain 5-limb uint64 pointer instead of any caller struct.
This asset covers only the block-processing update; Sum, Verify,
Initialize and New stay outside its match_rules.

## Semantics

Per full 16-byte block: h = ((h + m + 2^128) * r) mod 2^130 - 5, where the
2^128 bit is the mandatory padding of every full block. A trailing partial
block of n bytes (n in 1..15) is zero-padded and terminated with one 0x01
byte at position n, i.e. its value is m + 2^(8n). A partial tail is
therefore final-only: callers buffer intermediate incomplete chunks and
call the update with either full blocks or the last tail, exactly like the
usual Write/Sum split. The accumulator stays partially reduced: entering h
< 8*2^128 and exiting h < 6*2^128 keep every h*r product below 2^128, so
the kernel can be called repeatedly on streams.

C entry point (c2plan9 slice expansion):
`void poly1305_mac_update_scalar(uint64_t *state, const uint8_t *msg, int64_t msg_len)`
with state = [h0, h1, h2, r0, r1] little-endian limbs; only limbs 0..2 are
written back, limbs 3..4 stay read-only. The key clamp (top 4 bits of both
r limbs clear, bits 0..1 of r0 clear) happens once at initialization, not
in the kernel. Stack use is one 16-byte tail buffer; no scratch block is
needed and the NOSPLIT 512-byte frame budget holds.

Pipeline per block, mirroring the reference amd64 assembly dataflow:

1. 3-limb add h += block + padding bit, carries as comparison masks.
2. 3x2 limb schoolbook multiply through six 128-bit wide products
   (`kp_u64_mul_wide`), column-summed with fully carried chains t0..t4.
   The clamped key keeps every product high half below 2^61, so paired
   high-half sums cannot wrap.
3. Crandall partial reduction with 2^130 = 5 (mod 2^130 - 5): keep the
   low 130 bits, add 5 * (T >> 130) as 4*X + X with X = T >> 130.

## Primitives

- `kp_load_le64` from `atoms/primitives/bitbuf_ops.h`: little-endian
  64-bit block loads.
- `kp_u64_mul_wide` from `atoms/primitives/crypto_storage_ops.h`:
  portable 64x64 to 128-bit wide multiply (128-bit fast path, 32-bit
  halves fallback). No new primitives are added by this asset.

## Constant-time rules

- No data-dependent branches or memory indexing; the tail length is
  public message metadata, so the two-step block/tail switch is fine.
- All carries ride comparison masks; do not introduce early-exit loops.
- Do not vectorize the serial carry chains; a future NEON 5x32-limb
  multiplier tier is a separate operator change and needs a real-machine
  ABBA comparison before it replaces this scalar tier.

## Known hazards

- Calling the update with a partial tail before the final chunk silently
  corrupts the tag: the 0x01 terminator is part of the final block only.
- Forgetting that the exit state is partially reduced (h can exceed the
  prime) breaks downstream consumers that assume a canonical h; only the
  finalize step canonicalizes.
- Hardcoding the clamp into the kernel double-clamps keys that were
  already masked at initialization and breaks the r < 2^61 bound
  reasoning used by the column sums.

## Verification

Differential oracle: an independent reference computes
h = ((h + m + pad) * r) mod 2^130 - 5 per block; the kernel result must be
congruent to it modulo 2^130 - 5 (not equal, the kernel keeps a partially
reduced h) and satisfy the exit bound h < 6*2^128. Cover: len = 0 (state
untouched), every tail length 1..15, len = 16 and 17, multi-call streams
split at the last block boundary, h2 in 0..5 at entry, unaligned msg, and
a guard page right behind msg + len.
