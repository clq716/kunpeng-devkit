# poseidon2-kb16-permute: Poseidon2 permutation, width 16, KoalaBear prime

## When to use

Callers porting ZK proving-system hash chains to Kunpeng arm64: any
Poseidon2 permutation over the 31-bit KoalaBear prime p = 2^31 - 2^24 + 1
(0x7f000001) with state width 16 and the reference round parameterization
n_full = 6, n_partial = 21. Typical source shapes are a Go
`permutation16x16x512` assembly entry or a generic
`func Permutation(input []field.Element)` in a sponge or compression
construction. The kernel takes one 16-word state and the caller's round
parameters; sponge absorbing, padding and digest truncation stay with the
caller. Poseidon variants with a different s-box degree (Poseidon1, Rescue,
MiMC) are excluded and route elsewhere.

## Semantics

All values are canonical residues in [0, p). Round flow, pinned from the
vector source and the pure reference:

1. External MDS once on the raw state, before any round key.
2. n_full/2 full rounds: add round_keys[r][0..15] to all 16 lanes, x^3
   s-box on all lanes, external MDS.
3. n_partial partial rounds: add round_keys[r][0] to lane 0 only, x^3
   s-box on lane 0 only, internal MDS.
4. n_full/2 full rounds as in step 2.

The s-box degree is 3: one square plus one multiply, two modular
multiplications per evaluation, not the three of an x^7 variant. The
external 16x16 matrix is the caller's parameter (row-major 256 entries);
`kp_poseidon2_kb16_default_ext_matrix` fills the standard construction
circ(2*M4, M4, M4, M4): each 4-lane block passes through the M4 circulant
2 3 1 1 / 1 2 3 1 / 1 1 2 3 / 3 1 1 2 with twice-weighted diagonal
blocks. As a round step the same map runs in place: apply the per-block
M4, then add the four per-column sums of the transformed blocks back to
every block. The internal matrix is
out[i] = sum_j state[j] + diag16[i]*state[i] with
diag16 = [-2, 1, 2, 1/2, 3, 4, -1/2, -3, -4, 1/2^8, 1/8, 1/2^24, -1/2^8,
-1/8, -1/16, -1/2^24]. Its 1/2^k entries never divide: each is k
successive parity-corrected halvings (x + p*(x&1)) / 2.

Round keys arrive as a flat array of (n_full + n_partial) * 16 residues,
one 16-slot block per round. Full rounds consume all 16 slots; partial
rounds consume slot 0 and ignore slots 1..15, matching the source's
per-round key slices.

## Porting notes

- 31-bit modular arithmetic needs no division: the product of two
  residues fits in uint64, so x*y mod p is one widening multiply and one
  remainder; adds are compare-and-subtract, and halving is the parity
  trick above.
- The NEON mod-p add is the three-instruction VADD / VSUB / VUMIN triple:
  compute a+b, subtract p unconditionally into a scratch lane, and take
  the per-lane minimum. The same shape with VSUB/VADD handles modular
  subtraction, and VSHL #1 reuses it for doubling.
- The s-box modular multiply widens with vmull on the low and high 32-bit
  halves and reduces with a scalar remainder per 64-bit product. The bare
  word pair in the vector source is different: it is a REDC Montgomery
  fold over words in R = 2^32 representation (low word times p-2 =
  -p^-1 mod 2^32, folded into the 64-bit product), and its shift-long
  blocks multiply by the Montgomery forms of the 2^-8 / 2^-24 diagonal
  constants. This kernel runs on canonical residues, so callers must
  convert Montgomery words out of that form before the call.
- The single-state contract gives NEON only per-lane uniform work (round
  key add, full-round s-box); the matrix dots and the diagonal matrix stay
  scalar. Batch throughput like the 4-lane vector source needs a future
  interleaved-batch tier.

## Good Case / Bad Case

Good: `s = kp_kb_add(s, rk[j])` before every s-box, each round using its
own 16-slot key block.

Bad: `s += rk[j]` with plain uint32 wraparound. Any sum that crosses 2^32
silently drops 2^32, which is not a multiple of p, and the permutation
output stays plausible-looking while no longer matching the reference.
Silent corruption of this kind passes eyeball checks and fails only
differential tests.

## Verification

- Differential oracle: the same 16-word state, external matrix and round
  keys run through the pure reference and through this kernel must agree
  word for word on all 16 outputs, on randomized states including all-zero
  and all-p-minus-1.
- Scalar-vs-NEON: identical inputs through both tiers must be
  bit-identical; run randomized states plus the fixed-point roundtrip
  check that permute(state) == permute(state) when the kernel is invoked
  twice on the same input.
- Matrix gate: the output of kp_poseidon2_kb16_default_ext_matrix must
  equal the dense external matrix of the source element for element.
- Range gate: every output word must be strictly below p.
