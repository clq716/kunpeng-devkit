# mldsa-ntt-base: forward and inverse NTT for ML-DSA coefficients over q = 8380417

## When to use

Use this kernel when porting ML-DSA (FIPS 204) signing or verification to
Kunpeng ARM64 and the target project carries no transform: the kernel moves a
degree-256 polynomial between ring representation and NTT representation
modulo q = 8380417. Source names in the wild are internalNTT,
internalInverseNTT, the internalNTTBase / internalInverseNTTBase vector twins
and the ringElement / nttElement array spellings, with a Go shape
`func internalNTT(f *ringElement)` on a [256]int32 array. Do not route the
pointwise siblings (nttMul, nttMulAcc, nttMatRowVecMul) that multiply two
already-transformed polynomials, Barrett-style reduction helpers, packing and
compression helpers, or ML-KEM transforms (modulus q = 3329) to this
operator.

## Semantics

- q = 8380417; coefficients are field elements in [0, q) held as int32.
- zeta = 1753 is a primitive 512th root of unity mod q (1753^256 = -1).
  The forward stage order consumes zetas_mont[k] = zeta_k * R mod q with
  R = 2^32 mod q = 4193792, k = 1..255 increasing; index 0 is unused.
- Forward: eight Cooley-Tukey stages, len = 128 down to 1, one zeta per
  group of 2*len coefficients: t = mulMont(zeta, f[i+len]);
  f[i+len] = reduceOnce(f[i] - t + q); f[i] = reduceOnce(f[i] + t).
- Inverse: eight Gentleman-Sande stages over the negated table
  qminus_mont[k] = q - zetas_mont[k], k = 255 down to 1:
  even' = reduceOnce(even + odd); odd' = mulMont(zeta, even - odd + q).
  After the last stage every coefficient is multiplied by 41978
  (= (256^-1 mod q) * (2^32)^2 mod q) with one more Montgomery reduction,
  so the output stays in the Montgomery domain:
  inverse(forward(f)) == f * R mod q elementwise.
- Reduction is the FIPS 204 Algorithm 49 Montgomery idiom:
  t = lo32(a*b) * 4236238847 (which is -q^-1 mod 2^32);
  result = (a*b + t*q) >> 32; one conditional subtract of q restores
  [0, q). Operands below q keep intermediates below 2q, so a single
  correction always suffices.

## NEON structure of the reference

The source vector form processes four coefficients per butterfly with all
constants pinned in registers: q in V31, the negated-inverse low word or a
precomputed lo32(zeta * qNegInv) vector in V30, the current zeta broadcast in
V7. The Base twin replaces each FEAT_RDM SQRDMLAH multiply-accumulate with
SQRDMULH plus an explicit VADD: the rounded high product, the q-scaled high
of the low-word correction, one right shift, and a sign-mask VAND/VADD that
applies the final q correction. Baseline ARMv8.0 cores run the Base twin; a
runtime FEAT_RDM check selects the fast twin.

- Stages len 128..4: MOVWU.P loads the next zeta word per group, VDUP
  broadcasts it to 4 lanes, one VLD1 pair feeds the butterfly and a
  16-byte post-index VST1.P pair stores.
- Stage len 2 packs two groups per vector through VZIP1/VZIP2 on the .D2
  halves; stage len 1 packs four groups through VUZP1/VUZP2 on the .S4
  lanes and re-zips for the store.
- The inverse walks its zeta words backwards with a MOVWU.W -4
  pre-decrement load, and both directions keep pre-reordered table
  variants (reversed blocks for the len=1 inverse stage, lane-duplicated
  blocks for the len=2 stages) so one VLD1.P fetches a whole vector of
  zetas. These variants are pure permutations of the two base tables and
  add no new constants. The inverse closes with a 32-iteration loop
  applying the 41978 scale to all 256 lanes through the same high-half
  Montgomery multiply.

## Zeta table layout

zetas_mont holds 256 int32 entries: entry 0 unused, entries 1..255 in
transform order (bit-reversed powers of 1753, Montgomery form). qminus_mont
is the entrywise negation q - zetas_mont[k]. The scalar kernel takes both
tables as parameters, n as the ring degree (canonical 256, power of two),
and treats n = 0 and n = 1 as no-ops. Other degrees need a recomputed
inverse-degree scale (n^-1 mod q) * (2^32)^2 mod q.

## Verification

1. Constants first: check R = 2^32 mod q equals 4193792,
   1753^256 mod q = q - 1, q * 4236238847 = -1 mod 2^32, and spot-check
   zetas_mont[k] against 1753^bitrev8(k) * R mod q.
2. Reference differential: port the pure-Go forward and inverse loops,
   fill the array with deterministic pseudo-random values in [0, q), and
   compare all 256 outputs after each transform.
3. Roundtrip: run the inverse on the forward output and require
   f * R mod q elementwise; a mismatch points at the 41978 scale or an
   off-by-one zeta index.
4. Range and safety: every output in [0, q), n = 0 and n = 1 leave the
   array untouched, and both entries run in place with the array ending
   at a guard page.

## Good case / bad case

Good: derive qminus_mont as q - zetas_mont[k] from the same q = 8380417
table, consume forward zetas left-to-right starting at index 1, inverse
zetas right-to-left starting at index 255, and apply the 41978 Montgomery
multiply after the last inverse stage.

Bad: reusing ML-KEM q = 3329 zeta tables or Barrett reduction constants
with q = 8380417. Both mistakes produce values that stay in range and look
plausible, so nothing traps; every downstream product lands in a wrong
algebraic domain and signing or verification silently corrupts. Validate
the modulus constants before the first butterfly.
