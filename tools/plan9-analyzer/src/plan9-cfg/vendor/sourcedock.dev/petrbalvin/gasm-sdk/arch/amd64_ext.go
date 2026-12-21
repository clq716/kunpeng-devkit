// Copyright (c) 2026 Petr Balvín <opensource@petrbalvin.org> (https://petrbalvin.org)
// SPDX-License-Identifier: BSD-3-Clause

// This file carries the amd64 side of the extended-instruction layer:
// instructions the Go toolchain does not know at all, described as data and
// validated against golden vectors from the Intel SDM rather than against the
// toolchain.  It sits beside the generated table, never inside it:
// arch/amd64_gen.go stays untouched, and asm.Encodable keeps answering false
// for every mnemonic here, so the layer stays out of the main encoders.
//
// The families are AVX512-BF16, AVX512-VP2INTERSECT and AVX512-FP16, the
// latter's scalar core with its imm8-control group, its packed 512-bit and
// VL arithmetic, the packed mirror of the imm8-control group, the embedded
// rounding of its FP operations and its fifteen packed conversion
// directions, in their EVEX register forms, the widening VCVTPH2PSX among
// them.  The encodings are transcribed
// from the SDM instruction entries and cross-checked against binutils-gdb's
// assembler testsuite; the golden vectors in amd64_ext_test.go pin the
// bytes.  VPOPCNTD and VPOPCNTQ, the third family of the 2026-09-19
// survey, no longer belong here: the Go toolchain's assembler knows them
// today, they live in the generated table and the EVEX encoder, and a word
// the toolchain lays down byte for byte is no extension.  The rule holds at
// the form, not at the mnemonic, and the duplicate audit of 2026-10-28
// measured it over the whole register: the six rows whose mnemonic the
// toolchain's anames table also carries, VPDPBUSD, VPDPBUSDS, VPDPWSSD,
// VPDPWSSDS, VPMADD52HUQ and VPMADD52LUQ, stay, because the toolchain's
// avx_optabs.go knows these six in EVEX alone: on the same register
// statement the live go1.27.3 assembler answers the 62 word where these
// rows answer the c4 VEX word of the AVX-VNNI and AVX-IFMA machines, and
// over the VEX memory, SIB and RIP spellings it refuses the statement
// outright, while every form the VEX rows refuse (the ZMM and high-register
// classes, the K-masked and .Z spellings) falls through and encodes byte
// for byte with the toolchain on both sides.  TestAmd64ExtVexDupAudit in
// the asm package pins the verdict.  VCVTPS2PH, VCVTUDQ2PS
// and the rest of the classic conversion set follow the same rule, which is
// why the conversions here are the FP16 directions the toolchain has never
// emitted.  Beside the FP16 scalar core the layer carries the packed FP16
// exponent extract and scale, VGETEXPPH and VSCALEFPH, and the AVX10.2 BF16
// set: the exponent, scale and square root over BF16 lanes, VGETEXPBF16,
// VSCALEFBF16 and VSQRTBF16, the min/max selection the FP16 and FP32 sets
// own mirrored as VMINMAXBF16, the four imm8 controls, VFPCLASSBF16 with
// its suffixed memory spellings, VRNDSCALEBF16, VREDUCEBF16 and
// VGETMANTBF16, the BF16 packed arithmetic the FP16 core mirrors, VADDBF16,
// VSUBBF16, VMULBF16, VDIVBF16, VMINBF16 and VMAXBF16, and the reciprocal
// and square-root estimates, VRCPBF16 and VRSQRTBF16 over BF16 lanes,
// VRCPPH and VRSQRTPH over FP16, every one of them words the local GNU
// assembler lays down and go tool asm has never known (measured 2026-10-28,
// "unrecognized instruction" on all twenty).
//
// The forms encode the unmasked shapes: register forms throughout, and the
// memory forms beside them, the scalar ones the manual spells m16, m32 and
// m64 and the packed ones with the broadcast factor, whose spelled factor
// the row enforces as its own (N is the row's element count, the memory
// width the plain spelling reads divided by the element size, the verdict
// GNU as 2.46.1 measures over every broadcast row), base-relative operands
// with the compressed ModR/M disp8*N and disp32 choices and the SIB byte RSP
// and R12 demand: the EVEX disp8 is the compressed displacement, scaled by
// the memory operand's width for the full-width vector shapes and by the
// element size for the scalar and broadcast ones, so a displacement the
// factor divides with a signed-byte quotient encodes as the quotient and
// every other displacement falls to disp32, the shapes GNU as 2.46.1 and
// go tool asm lay down alike (measured on the VPDPBUSD and VMOVUPS words).
// The scaled index and the broadcast lay the SIB byte and EVEX.b over the
// same displacement semantics, and the baseless spellings the absolute
// address and the index-only form carry, whose SIB base field 101 under
// mod 00 forces the displacement to disp32, beside the RIP-relative form
// 8(IP), whose mod 00, r/m 101 reads no disp8 at all and takes no index,
// the displacement disp32 whether written or not (the words GNU as 2.46.1
// lays down for the same spellings, measured 2026-10-21).  The FP
// destinations take the
// write mask beside all of it, the explicit K operand with the .Z tail, the
// packed and the scalar vector-register destinations alike: EVEX.aaa carries
// the masking register and EVEX.z the zeroing bit, K0 masks nothing.  The
// compares' opmask destinations take the merge mask alone, the the K operand
// GNU as 2.46.1 lays down while refusing the zeroing on every k destination
// ("unsupported masking"); the other opmask destinations, the
// general-register converts, VMOVW and the store shapes take no mask at all
// (the store's m16 destination the manual spells masked alone).
// The FP destinations take
// the embedded rounding beside that, the .SAE and .RNE through
// .RTZ decorations: EVEX.b selects the rounding context and EVEX.RC,
// the L'L bits it replaces, the mode, on the 512-bit and scalar register
// forms alone, exactly the two lengths whose word has no vector length left
// to lose.
//
// Beside the EVEX and VEX rows the layer carries the legacy-prefixed words
// the toolchain has no row for.  The 0F38 class holds the direct stores and
// the ordered read-modify-writes whose templates name their own REX demand
// and mandatory prefix: no compressed displacement exists on the class, the
// memory operands keeping the classic disp8 and disp32 choices, and the
// register width a row takes is the width its REX.W demand names, not a bit
// of the emitted word.  The two-byte opcodes hold the system and control
// words: the zero-operand set (SERIALIZE, WBNOINVD, the UINTR quartet
// CLUI, STUI, TESTUI and UIRET, WRMSRNS and the MSR-list pair RDMSRLIST
// and WRMSRLIST, the SGX entrances ENCLS and ENCLU, the VMX trio VMCALL,
// VMLAUNCH and VMRESUME, the SVM set VMLOAD, VMSAVE, CLGI, STGI and
// SKINIT, and the single-purpose host words RDPRU, CLZERO, MCOMMIT,
// INVLPGB, TLBSYNC, PVALIDATE, RMPADJUST and RMPQUERY), LKGS with its r16
// and m16 forms, SENDUIPI with its one 64-bit register, and the PREFETCHIT0
// and PREFETCHIT1 m8 prefetch hints, and the CET shadow stack: the
// zero-operand SAVEPREVSSP and SETSSBSY, the register-only INCSSPQ and
// RDSSPQ whose words demand REX.W, the memory-only busy-bit pair
// RSTORSSP and CLRSSBSY, and the four direct shadow-stack writes WRSSD,
// WRSSQ and the user-space WRUSSD and WRUSSQ pair sharing the store
// shape of the MOVDIRI family.  The APX spellings of the same four writes
// ride beside the legacy rows, EVEX map 4 words reaching the high sixteen
// general registers and addressing through high bases and indices on the
// B bar prime and byte-two bits, the legacy word still the one the low
// operands spell, the table order laying that split.  The APX status-flags
// suppression follows: the .NF spellings of the arithmetic the census
// measured, ADD and INC and LZCNT over EVEX map 4 with EVEX.NF laid from
// the suffix, the two-operand directions split as the legacy words split
// them, the immediate at the imm8 and imm32 boundary and the three-operand
// new-data-destination form riding EVEX.ND into EVEX.vvvv.  The rows are
// the suppressed word alone: an unsuffixed statement never resolves on
// them, the legacy paths staying theirs.  The plain new-data-destination
// forms follow beside the suppression, EVEX.ND laid and EVEX.NF clear on
// words no .NF spelling may claim: the ADD and SUB arithmetic in both
// directions and both immediate words, the INC and NEG class promoted by
// the third destination, the IMUL multiply and the CMOVcc conditional
// move on the r/m-first direction, and the ROR rotate with the count
// staying in CL, every word measured on GNU as 2.46.1 (2026-10-31).  The
// KeyLocker
// wide AES set closes the legacy block: AESENCWIDE128KL, AESDECWIDE128KL,
// AESENCWIDE256KL and AESDECWIDE256KL, the F3-prefixed 0F38 D8 slashes
// whose ModR/M reg field names the instruction and whose one memory
// operand is the whole spelling.  Their templates are three, four or five
// bytes: an optional F2 or F3 mandatory prefix ahead of the 0F escape,
// and, on the rows demanding the 64-bit width, a leading REX slot
// carrying the W demand ahead of that prefix, the convention the legacy
// store rows already carry; their memory forms keep the classic
// displacement choices no legacy word scales.  The dword spellings of
// the register pair, INCSSPD and RDSSPD, are the GNU assembler's words
// (measured 2026-10-28) and stay unregistered: no amd64 form takes one
// 32-bit register in the ModR/M r/m field, and adding one reaches the
// shared form switches outside this file.  Beside the legacy words the
// layer carries the AVX10.2 and AMD EVEX sets that ride the new maps: the
// MOVRS read-shared vector moves VMOVRSB, VMOVRSW, VMOVRSD and VMOVRSQ in
// EVEX map 5, and the AMD AVX512-BMM triple VBMACOR16X16X16,
// VBMACXOR16X16X16 and VBITREVB in EVEX map 6, the map number riding the
// template's byte one exactly the vector rows carry it.  Every row's bytes
// are quoted from the local GNU assembler, the oracle the toolchain's
// absence leaves.

package arch

import (
	"errors"
	"fmt"
	"strings"
)

// refusal is the layer's deferred error: the ambiguity probe and the
// registry's resolution walk encode candidates until one takes the
// operands, so most refusals built along the way are discarded without
// ever being read.  A fmt.Errorf would have formatted its sentence at the
// rejection itself; this type carries the format and its arguments and
// spells the text only when the error surfaces to a caller, the words at
// the surface unchanged.
type refusal struct {
	format string
	args   []any
}

// Error renders the refusal sentence, the one place the text is built.
func (r *refusal) Error() string {
	return fmt.Sprintf(r.format, r.args...)
}

// errorf names a refusal the encode path rejects, its text deferred as the
// refusal type describes.
func errorf(format string, args ...any) error {
	return &refusal{format, args}
}

// errRowDeclined is the probe context's verdict.  The ambiguity probe asks
// one row at a time whether it takes the operands, and reads the answer off
// the error's absence alone, never off its text, so a declined row hands
// back this shared value and the encode tree allocates no refusal and packs
// no arguments for a sentence no one reads.  The user-facing paths never see
// it: they encode with the probe context clear, where every decline still
// names itself in full and refusal renders the sentence at the surface, the
// words unchanged.
var errRowDeclined = errors.New("arch: the amd64 row declined the operands")

// The features the amd64 layer covers.
const (
	ExtFeatureBF16         ExtFeature = "avx512bf16"
	ExtFeatureVP2INTERSECT ExtFeature = "avx512vp2intersect"
	ExtFeatureFP16         ExtFeature = "avx512fp16"
	ExtFeatureVnni         ExtFeature = "avxvnni"
	ExtFeatureVnniInt16    ExtFeature = "avxvnniint16"
	ExtFeatureVnniInt8     ExtFeature = "avxvnniint8"
	ExtFeatureSM4          ExtFeature = "sm4"
	ExtFeatureSM3          ExtFeature = "sm3"
	ExtFeatureAVX102       ExtFeature = "avx102"
	ExtFeatureAvxIfma      ExtFeature = "avxifma"
	ExtFeatureMovdiri      ExtFeature = "movdiri"
	ExtFeatureWideKL       ExtFeature = "widekl"
	ExtFeatureMovrs        ExtFeature = "movrs"
	ExtFeatureAVX512BMM    ExtFeature = "avx512bmm"
	ExtFeatureRAOInt       ExtFeature = "raoint"
	ExtFeatureMovdir64B    ExtFeature = "movdir64b"
	ExtFeatureEnqcmd       ExtFeature = "enqcmd"
	ExtFeatureCmpccXadd    ExtFeature = "cmpccxadd"
	ExtFeatureSerialize    ExtFeature = "serialize"
	ExtFeatureWBNOINVD     ExtFeature = "wbnoinvd"
	ExtFeatureUINTR        ExtFeature = "uintr"
	ExtFeatureMSRNS        ExtFeature = "msrns"
	ExtFeatureMSRList      ExtFeature = "msrlist"
	ExtFeatureLKGS         ExtFeature = "lkgs"
	ExtFeaturePrefetchIT   ExtFeature = "prefetchit"
	ExtFeatureAVXNEConvert ExtFeature = "avxneconvert"
	ExtFeatureCET          ExtFeature = "cet"
	ExtFeatureSGX          ExtFeature = "sgx"
	ExtFeatureVMX          ExtFeature = "vmx"
	ExtFeatureSVM          ExtFeature = "svm"
	ExtFeatureSNP          ExtFeature = "snp"
	ExtFeatureRDPRU        ExtFeature = "rdpru"
	ExtFeatureAPX          ExtFeature = "apx"
	ExtFeatureCLZERO       ExtFeature = "clzero"
	ExtFeatureMCommit      ExtFeature = "mcommit"
	ExtFeatureInvlpgb      ExtFeature = "invlpgb"
)

// ExtXmm, ExtYmm and ExtZmm build vector operands of the three EVEX register
// widths, VADDPS ZMM1, ZMM2, ZMM3 style.  The register number runs 0..31,
// XMM16 and above included: EVEX carries five register bits in every
// position, and the golden vectors exercise the high registers on purpose.
func ExtXmm(reg int) ExtOperand { return ExtOperand{Kind: ExtXMM, Reg: reg} }
func ExtYmm(reg int) ExtOperand { return ExtOperand{Kind: ExtYMM, Reg: reg} }
func ExtZmm(reg int) ExtOperand { return ExtOperand{Kind: ExtZMM, Reg: reg} }

// ExtMask builds an opmask operand, VP2INTERSECTD K1, ZMM2, ZMM3 style.  The
// register number runs 0..7.
func ExtMask(reg int) ExtOperand { return ExtOperand{Kind: ExtKReg, Reg: reg} }

// ExtWriteMasked builds the write-masked spelling of a packed destination,
// the explicit K operand with the .Z tail: only the lanes mask selects take the result, and the
// zeroing flag turns the inactive lanes into zeros instead of keeping the
// destination's.  The register runs 1..7, K0 never masks.
func ExtWriteMasked(dest ExtOperand, mask int, zeroing bool) ExtOperand {
	dest.Mask = mask
	dest.HasMask = true
	dest.Zeroing = zeroing
	return dest
}

// ExtGpr32 and ExtGpr64 build general-register operands, VCVTSI2SH XMM1,
// XMM2, EAX style.  The register number runs 0..15.
func ExtGpr32(reg int) ExtOperand { return ExtOperand{Kind: ExtR32, Reg: reg} }
func ExtGpr64(reg int) ExtOperand { return ExtOperand{Kind: ExtR64, Reg: reg} }

// ExtGpr16 builds the 16-bit general-register operand the LKGS form reads,
// LKGS AX style.  The register number runs 0..15.
func ExtGpr16(reg int) ExtOperand { return ExtOperand{Kind: ExtR16, Reg: reg} }

// amd64LengthClass reads the vector length the template encodes out of the
// L'L field of the EVEX byte three and names the register class every vector
// operand of that entry must carry.
func amd64LengthClass(b []byte) ExtOperandKind {
	switch (b[3] >> 5) & 3 {
	case 0:
		return ExtXMM
	case 1:
		return ExtYMM
	default:
		return ExtZMM
	}
}

// amd64VexLengthClass reads the vector length a VEX template encodes out of
// VEX.L, bit two of byte two, and names the register class every vector
// operand of that entry must carry.  VEX names no 512-bit class.
func amd64VexLengthClass(b []byte) ExtOperandKind {
	if b[2]&0x04 != 0 {
		return ExtYMM
	}
	return ExtXMM
}

// amd64HalfClass names the half-width companion of a vector class, the
// destination class of the narrow conversions.  At 128 bits the companion is
// the class itself, which is what the manual gives for the narrowest form.
func amd64HalfClass(k ExtOperandKind) ExtOperandKind {
	switch k {
	case ExtZMM:
		return ExtYMM
	case ExtYMM:
		return ExtXMM
	default:
		return ExtXMM
	}
}

// amd64Encode returns the template with the register-derived bits filled in:
// dest and rm are register numbers for the ModR/M reg and r/m fields, vvvv is
// the third-operand register or -1 when the form leaves it unused.  The EVEX
// plumbing follows the encoder in asm: reg[3] rides R bar and reg[4] R prime
// bar, rm[3] rides B bar, and in a register form rm[4] rides X bar, while
// vvvv[4] rides V prime bar in byte three.
func amd64Encode(b []byte, dest, vvvv, rm int) []byte {
	out := make([]byte, len(b), len(b)+6) // slack: a displacement tail and an imm8 ride the same buffer
	copy(out, b)
	rBar, rPrimeBar := 1, 1
	if dest&8 != 0 {
		rBar = 0
	}
	if dest&16 != 0 {
		rPrimeBar = 0
	}
	xBar, bBar := 1, 1
	if rm&8 != 0 {
		bBar = 0
	}
	if rm&16 != 0 {
		xBar = 0
	}
	out[1] |= byte(rBar<<7 | xBar<<6 | bBar<<5 | rPrimeBar<<4)
	vBar, vPrimeBar := 15, 1
	if vvvv >= 0 {
		vBar = 15 - (vvvv & 15)
		if vvvv&16 != 0 {
			vPrimeBar = 0
		}
	}
	out[2] |= byte(vBar << 3)
	out[3] |= byte(vPrimeBar << 3)
	out[5] |= byte((dest&7)<<3 | rm&7)
	return out
}

// amd64EncodeVex returns a VEX template with the register-derived bits
// filled in, the mirror amd64Encode is over the EVEX layout: dest and rm
// are register numbers for the ModR/M reg and r/m fields and vvvv the third
// operand's register or -1 when the form leaves it unused.  The three
// register bits VEX carries ride R bar, X bar and B bar in byte one beside
// the map, and vvvv keeps its complement in byte two, where the W, L and pp
// bits the template carries stay untouched.  The registers run 0..15: a VEX
// word names no register above them, and the vector check upstream refuses
// one before the bits could wrap.
func amd64EncodeVex(b []byte, dest, vvvv, rm int) []byte {
	out := make([]byte, len(b), len(b)+6) // slack: a displacement tail and an imm8 ride the same buffer
	copy(out, b)
	rBar, xBar, bBar := 1, 1, 1
	if dest&8 != 0 {
		rBar = 0
	}
	if rm&8 != 0 {
		bBar = 0
	}
	if rm&16 != 0 {
		xBar = 0
	}
	out[1] |= byte(rBar<<7 | xBar<<6 | bBar<<5)
	vBar := 15
	if vvvv >= 0 {
		vBar = 15 - vvvv
	}
	out[2] |= byte(vBar << 3)
	out[4] |= byte((dest&7)<<3 | rm&7)
	return out
}

// amd64EncodeVexMemory returns a VEX template with a base-relative memory
// operand filled in: dest and vvvv keep their register meanings, the ModR/M
// r/m field carries the base, and the mod bits and displacement bytes follow
// the canonical choices amd64EncodeMemory makes over the EVEX words, the
// classic ones no VEX word scales.  The operand must have passed
// amd64Memory first.
func amd64EncodeVexMemory(b []byte, dest, vvvv, base int, disp int64) []byte {
	out := amd64EncodeVex(b, dest, vvvv, base)
	rm := base & 7
	mod, val, n := amd64DispTail(disp, rm == 5)
	out[4] = out[4]&0x3f | mod<<6
	if rm == 4 {
		// RSP and R12 need the SIB byte: no index, base 100.
		out = append(out, 0x24)
	}
	return amd64AppendDisp(out, val, n)
}

// amd64EncodeVexScaledMemory returns a VEX template with a
// base-plus-scaled-index memory operand filled in, the mirror
// amd64EncodeScaledMemory is: the SIB byte follows the ModR/M and carries
// the scale field, the index and the base, whose number rides the r/m field
// as 100, and VEX.X changes meaning from the register's bit four to the
// index's bit three, so it clears when the index sits above 7.  The
// displacement choices stay the canonical ones, with the RBP and R13 bases
// keeping their forced displacement.
func amd64EncodeVexScaledMemory(b []byte, dest, vvvv, base, index, scale int, disp int64) []byte {
	out := amd64EncodeVex(b, dest, vvvv, base)
	if index&8 != 0 {
		out[1] &^= 0x40
	}
	rm := base & 7
	mod, val, n := amd64DispTail(disp, rm == 5)
	out[4] = out[4]&0x38 | mod<<6 | 4
	out = append(out, amd64Sib(rm, index, scale))
	return amd64AppendDisp(out, val, n)
}

// amd64Memory validates a memory operand of an amd64 entry: no arrangement
// and no qualifier, a base general register inside 0-15 or the baseless
// absolute, a signed 32-bit displacement and no shift.  The base number
// rides the operand's Reg and the displacement its Imm.  A broadcast
// spelling is refused unless the entry carries Bcast: the scalar forms read
// a plain m16 and the full-width sources a plain vector, and neither splats.
func (in ExtInstr) amd64Memory(op ExtOperand, pos int) (base int, disp int64, err error) {
	return in.amd64MemorySpan(op, pos, 15, false)
}

// amd64MemorySpan is amd64Memory's validator over the base span the entry's
// escape names: the classic words address through bases 0-15, the APX EVEX
// rows widen the span to 0-31, their B prime and X bar prime bits reaching
// the high sixteen.  The refusal text names the span it checked, so the
// narrow words' diagnostics stay word for word what they were.
func (in ExtInstr) amd64MemorySpan(op ExtOperand, pos, baseMax int, probe bool) (base int, disp int64, err error) {
	if op.Kind != ExtMem {
		if probe {
			return 0, 0, errRowDeclined
		}
		return 0, 0, errorf("%s: operand %d wants a memory operand, got %s", in.Name, pos, op.Kind)
	}
	if op.Arr != ExtArrNone {
		if probe {
			return 0, 0, errRowDeclined
		}
		return 0, 0, errorf("%s: operand %d carries an arrangement suffix, the amd64 layer takes none", in.Name, pos)
	}
	if op.Qual != ExtQualNone {
		if probe {
			return 0, 0, errRowDeclined
		}
		return 0, 0, errorf("%s: operand %d carries a predicate qualifier, the amd64 layer takes none", in.Name, pos)
	}
	if op.HasMask {
		if probe {
			return 0, 0, errRowDeclined
		}
		return 0, 0, errorf("%s: operand %d carries a write mask, the memory operand takes none", in.Name, pos)
	}
	if op.Zeroing {
		if probe {
			return 0, 0, errRowDeclined
		}
		return 0, 0, errorf("%s: operand %d carries zeroing, the memory operand takes none", in.Name, pos)
	}
	if op.HasShift {
		if probe {
			return 0, 0, errRowDeclined
		}
		return 0, 0, errorf("%s: operand %d carries a shift, the amd64 memory forms take none", in.Name, pos)
	}
	if op.Round != ExtRoundNone {
		if probe {
			return 0, 0, errRowDeclined
		}
		return 0, 0, errorf("%s: operand %d carries a rounding control, the memory operand takes none", in.Name, pos)
	}
	if op.Broadcast && !in.Bcast {
		if probe {
			return 0, 0, errRowDeclined
		}
		return 0, 0, errorf("%s: operand %d carries a broadcast, the entry's memory operand takes none", in.Name, pos)
	}
	if op.Broadcast && op.BcastN != 0 {
		if implied := in.BcastFactor(); op.BcastN != implied {
			if probe {
				return 0, 0, errRowDeclined
			}
			return 0, 0, errorf("%s: operand %d carries the broadcast .%d, the row broadcasts .%d: unsupported broadcast", in.Name, pos, op.BcastN, implied)
		}
	}
	if op.Reg != ExtBaseless && op.Reg != ExtRipBase && (op.Reg < 0 || op.Reg > baseMax) {
		if probe {
			return 0, 0, errRowDeclined
		}
		return 0, 0, errorf("%s: operand %d names base register %d, outside 0-%d, the baseless absolute and the RIP-relative base", in.Name, pos, op.Reg, baseMax)
	}
	if op.Reg == ExtRipBase && op.HasIndex {
		if probe {
			return 0, 0, errRowDeclined
		}
		return 0, 0, errorf("%s: operand %d carries a scaled index beside the RIP-relative base, the r/m field addresses through its displacement alone", in.Name, pos)
	}
	if op.Imm < -1<<31 || op.Imm >= 1<<31 {
		if probe {
			return 0, 0, errRowDeclined
		}
		return 0, 0, errorf("%s: operand %d carries displacement %d, outside the signed 32-bit range", in.Name, pos, op.Imm)
	}
	return op.Reg, op.Imm, nil
}

// amd64DispTail names the classic displacement bytes and their ModR/M mod
// field, the choice a VEX word makes: no bytes at displacement zero, a plain
// disp8 when the value fits a signed byte and a disp32 otherwise.  The force
// flag makes a zero displacement encode anyway, the mod-01 shape the RBP and
// R13 bases demand, whose bare r/m 101 would otherwise address RIP-relative.
// The val and n pair names the bytes amd64AppendDisp lays; no displacement
// costs a buffer of its own.
func amd64DispTail(disp int64, force bool) (mod byte, val int64, n int) {
	if !force && disp == 0 {
		return 0, 0, 0
	}
	if disp >= -128 && disp <= 127 {
		return 1, disp, 1
	}
	return 2, disp, 4
}

// amd64DispTailScaled lays the displacement bytes and ModR/M mod field of an
// EVEX memory operand, whose disp8 is the compressed displacement the SDM
// spells disp8*N: the byte names the displacement in units of the factor, so a
// displacement the factor divides with a quotient inside the signed byte range
// encodes as that quotient and every other displacement falls to the disp32
// shape, the one size a compressed byte cannot name.  The factor is the memory
// operand's width in bytes for the full-width vector shapes (the governing
// length, halved under ExtFormAmdVec2Wide and quartered under
// ExtFormAmdVec2Quarter, whose sources are the half and quarter companions)
// and the element size for the scalar and broadcast shapes, which DispFactor
// reads off the entry.  The force flag keeps the zero
// displacement of the RBP and R13 bases encoding as amd64DispTail lays it.
func amd64DispTailScaled(disp int64, force bool, factor int) (mod byte, val int64, n int) {
	if !force && disp == 0 {
		return 0, 0, 0
	}
	if q := disp / int64(factor); disp%int64(factor) == 0 && q >= -128 && q <= 127 {
		return 1, q, 1
	}
	return 2, disp, 4
}

// amd64AppendDisp lays the n displacement bytes an amd64DispTail choice
// names: the compressed quotient as one disp8, the displacement whole as
// disp32, and nothing for the mod-00 zero.  The builder's buffer carries the
// slack for every shape, so appending names no allocation of its own.
func amd64AppendDisp(out []byte, val int64, n int) []byte {
	if n == 0 {
		return out
	}
	out = append(out, byte(val))
	if n == 4 {
		out = append(out, byte(val>>8), byte(val>>16), byte(val>>24))
	}
	return out
}

// DispFactor names the compressed-displacement factor of the amd64 entry's
// memory position for one of its spellings, the one source of truth the
// encoder and the disassembler's displacement pass both consume: the
// broadcast reads a single element, whose byte size the entry's Elem
// declares, and a plain memory operand reads the element too where the
// entry's memory position is scalar (the m16, m32 and m64 shapes, which
// carry Elem and no Bcast); every other plain spelling reads a full-width
// vector, whose width the governing L'L field names, halved under the
// widening ExtFormAmdVec2Wide and quartered under ExtFormAmdVec2Quarter,
// whose memory operands are the half and quarter companions the manual
// spells m256, m128, m64 and m32.  A VEX row never asks: its words carry
// the classic displacement amd64DispTail lays.
func (in ExtInstr) DispFactor(broadcast bool) int {
	if in.Elem > 0 && (broadcast || !in.Bcast) {
		return in.Elem
	}
	ll := (in.Bytes[3] >> 5) & 3
	switch in.Form {
	case ExtFormAmdVec2Wide:
		return 8 << ll
	case ExtFormAmdVec2Quarter:
		return 4 << ll
	default:
		return 16 << ll
	}
}

// BcastFactor names the broadcast factor factor the entry's broadcast spelling takes:
// the single element the memory position reads splats across every lane of
// the row's full-width vector, so the factor is the vector's element count,
// the memory width the plain spelling reads divided by the element size
// Elem names.  The factor is the row's own, and a spelled broadcast factor matches
// the row only at it: GNU as 2.46.1, measured over every broadcast row of
// the layer at every destination width, accepts the resolving row's factor
// alone and refuses every other well-formed factor ("unsupported broadcast
// for `vaddph'"), the spelled factor resolving the row where several
// lengths share the destination class, and refuses {1to0}, {1to1} and
// {1to64} outright as factors no row spells ("Unsupported broadcast:
// `{1to1}'").  Zero where the entry takes no broadcast.
func (in ExtInstr) BcastFactor() int {
	if in.Elem <= 0 {
		return 0
	}
	ll := (in.Bytes[3] >> 5) & 3
	width := 16 << ll
	switch in.Form {
	case ExtFormAmdVec2Wide:
		width = 8 << ll
	case ExtFormAmdVec2Quarter:
		width = 4 << ll
	}
	return width / in.Elem
}

// amd64Sib builds the SIB byte the scaled forms carry: the scale field over
// the index and the base, whose number rides the r/m field.
func amd64Sib(base, index, scale int) byte {
	sib := byte(base & 7)
	sib |= byte(index&7) << 3
	switch scale {
	case 2:
		sib |= 1 << 6
	case 4:
		sib |= 2 << 6
	case 8:
		sib |= 3 << 6
	}
	return sib
}

// amd64EncodeMemory returns the register-form template with a base-relative
// memory operand filled in: dest and vvvv keep their register meanings, the
// ModR/M r/m field carries the base, and the high base bit rides EVEX.B as
// amd64Encode lays it.  The ModR/M mod bits and the trailing SIB and
// displacement bytes follow the compressed disp8*N choices amd64DispTailScaled
// makes over the entry's factor, which the operand must have passed
// amd64Memory first.
func amd64EncodeMemory(b []byte, dest, vvvv, base int, disp int64, factor int) []byte {
	out := amd64Encode(b, dest, vvvv, base)
	rm := base & 7
	mod, val, n := amd64DispTailScaled(disp, rm == 5, factor)
	out[5] = out[5]&0x3f | mod<<6
	if rm == 4 {
		// RSP and R12 need the SIB byte: no index, base 100.
		out = append(out, 0x24)
	}
	return amd64AppendDisp(out, val, n)
}

// amd64EncodeBroadcast returns the memory encoding with EVEX.b set: the
// broadcast factor, whose single element the hardware splats across every
// lane of the destination.  EVEX.b is bit 4 of byte three, and the ModR/M,
// SIB and displacement bytes keep the compressed semantics
// amd64EncodeMemory chooses over the broadcast's element factor; only the
// prefix bit changes.  The operand must have passed amd64Memory on an entry
// that carries Bcast.
func amd64EncodeBroadcast(b []byte, dest, vvvv, base int, disp int64, factor int) []byte {
	out := amd64EncodeMemory(b, dest, vvvv, base, disp, factor)
	out[3] |= 0x10
	return out
}

// amd64EncodeScaledMemory returns the register-form template with a
// base-plus-scaled-index memory operand filled in: the SIB byte follows the
// ModR/M and carries the scale field, the index and the base, whose number
// rides the r/m field as 100.  In a SIB form EVEX.B keeps carrying base bit
// three, as amd64Encode laid it from the base, and EVEX.X changes meaning
// from the register's bit four to the index's bit three, so it clears when
// the index sits above 7.  The ModR/M and displacement choices stay the
// compressed ones amd64EncodeMemory makes, with the RBP and R13 bases
// keeping their forced displacement: with a SIB byte present, mod 00 with
// base 101 addresses baseless disp32, never through the base.
func amd64EncodeScaledMemory(b []byte, dest, vvvv, base, index, scale int, disp int64, factor int) []byte {
	out := amd64Encode(b, dest, vvvv, base)
	if index&8 != 0 {
		out[1] &^= 0x40
	}
	rm := base & 7
	mod, val, n := amd64DispTailScaled(disp, rm == 5, factor)
	out[5] = out[5]&0x38 | mod<<6 | 4
	out = append(out, amd64Sib(rm, index, scale))
	return amd64AppendDisp(out, val, n)
}

// ExtBaseless is the base register value that spells a memory operand with no
// base: the absolute address, a bare displacement, and the index-only form
// off(index*scale) over it.  The SIB byte addresses both through its base
// field 101 under mod 00, which forces the displacement to disp32.
const ExtBaseless = -1

// ExtRipBase is the base register value that spells the RIP-relative memory
// operand, 8(IP) style: no base register, the displacement measured from the
// address of the next instruction.  Its ModR/M is mod 00, r/m 101 with no SIB
// byte, so the displacement is disp32 whether written or not, and no scaled
// index may join the form, the r/m field alone carrying the base.
const ExtRipBase = -2

// ExtAbsolute builds the baseless absolute memory operand, 4660 style: the
// bare displacement with no base register and no index, whose ModR/M is
// mod 00, r/m 100 with a SIB byte of 0x25 and the displacement as disp32.
func ExtAbsolute(disp int64) ExtOperand {
	return ExtOperand{Kind: ExtMem, Reg: ExtBaseless, Imm: disp}
}

// ExtAbsoluteIndex builds the baseless indexed memory operand, 8(RCX*1)
// style: no base register, one scaled index, the SIB base field 101 under
// mod 00 and the displacement as disp32.
func ExtAbsoluteIndex(index, scale int, disp int64) ExtOperand {
	return ExtOperand{Kind: ExtMem, Reg: ExtBaseless, Imm: disp, Index: index, Scale: scale, HasIndex: true}
}

// ExtRipRelative builds the RIP-relative memory operand, 8(IP) style: the
// displacement measured from the instruction pointer, whose ModR/M is
// mod 00, r/m 101 with no SIB byte and the displacement as disp32.  The
// spelling is the one the disassembler's renders carry, IP the name the
// GoSyntax conventions give the instruction pointer in a memory reference,
// so a rendered RIP-relative operand re-assembles to its own bytes.
func ExtRipRelative(disp int64) ExtOperand {
	return ExtOperand{Kind: ExtMem, Reg: ExtRipBase, Imm: disp}
}

// amd64EncodeRip returns the register-form template with the RIP-relative
// memory operand filled in: mod 00, r/m 101, no SIB byte and the displacement
// as disp32, the one displacement choice the form carries, RIP-relative
// addressing reading no disp8 at all.  The operand must have passed
// amd64Memory with the RIP base.
func amd64EncodeRip(b []byte, dest, vvvv int, disp int64) []byte {
	out := amd64Encode(b, dest, vvvv, 5)
	out[5] = out[5]&0x38 | 5
	return append(out, byte(disp), byte(disp>>8), byte(disp>>16), byte(disp>>24))
}

// amd64EncodeVexRip returns a VEX template with the RIP-relative memory
// operand filled in, the mirror amd64EncodeRip is over the VEX words: mod 00,
// r/m 101, no SIB byte and the forced disp32.  The operand must have passed
// amd64Memory with the RIP base.
func amd64EncodeVexRip(b []byte, dest, vvvv int, disp int64) []byte {
	out := amd64EncodeVex(b, dest, vvvv, 5)
	out[4] = out[4]&0x38 | 5
	return append(out, byte(disp), byte(disp>>8), byte(disp>>16), byte(disp>>24))
}

// amd64EncodeBaseless returns the register-form template with a baseless
// memory operand filled in: the absolute address and the index-only form,
// whose ModR/M is mod 00, r/m 100 and whose SIB byte carries the optional
// scaled index over base field 101.  Under mod 00 that base field addresses
// the displacement alone, so the displacement is disp32 whether written or
// not, and no disp8 choice exists; EVEX.X keeps its index meaning, clearing
// on an index above 7, and EVEX.B stays set the way the absent base leaves
// it.  The operand must have passed amd64Memory with the baseless base.
func amd64EncodeBaseless(b []byte, dest, vvvv, index, scale int, disp int64) []byte {
	out := amd64Encode(b, dest, vvvv, 4)
	sib := byte(0x25)
	if index >= 0 {
		if index&8 != 0 {
			out[1] &^= 0x40
		}
		sib = amd64Sib(5, index, scale)
	}
	out[5] = out[5]&0x38 | 4
	return append(out, sib, byte(disp), byte(disp>>8), byte(disp>>16), byte(disp>>24))
}

// amd64EncodeVexBaseless returns a VEX template with a baseless memory
// operand filled in, the mirror amd64EncodeBaseless is over the VEX words:
// mod 00, r/m 100, the SIB byte's base field 101 and the forced disp32, with
// VEX.X clearing on an index above 7 and VEX.B staying set over the absent
// base.  The operand must have passed amd64Memory with the baseless base.
func amd64EncodeVexBaseless(b []byte, dest, vvvv, index, scale int, disp int64) []byte {
	out := amd64EncodeVex(b, dest, vvvv, 4)
	sib := byte(0x25)
	if index >= 0 {
		if index&8 != 0 {
			out[1] &^= 0x40
		}
		sib = amd64Sib(5, index, scale)
	}
	out[4] = out[4]&0x38 | 4
	return append(out, sib, byte(disp), byte(disp>>8), byte(disp>>16), byte(disp>>24))
}

// amd64Index validates the scaled index of a memory operand: a general
// register inside 0-15 and never RSP, whose SIB encoding 100 means no index,
// and a scale the byte multipliers carry.
func (in ExtInstr) amd64Index(op ExtOperand, pos int) (index, scale int, err error) {
	return in.amd64IndexSpan(op, pos, 15, false)
}

// amd64IndexSpan is amd64Index's validator over the index span the entry's
// escape names: the classic words run 0-15, the APX EVEX rows widen to 0-31
// on X bar prime, and RSP alone stays refused, its SIB field 100 naming no
// index whatever the extension bits say.
func (in ExtInstr) amd64IndexSpan(op ExtOperand, pos, indexMax int, probe bool) (index, scale int, err error) {
	if op.Index < 0 || op.Index > indexMax {
		if probe {
			return 0, 0, errRowDeclined
		}
		return 0, 0, errorf("%s: operand %d names index register %d, outside 0-%d", in.Name, pos, op.Index, indexMax)
	}
	if op.Index == 4 {
		if probe {
			return 0, 0, errRowDeclined
		}
		return 0, 0, errorf("%s: operand %d names RSP as the index, which the SIB byte cannot encode", in.Name, pos)
	}
	switch op.Scale {
	case 1, 2, 4, 8:
	default:
		if probe {
			return 0, 0, errRowDeclined
		}
		return 0, 0, errorf("%s: operand %d carries a scale of %d, outside the byte multipliers 1, 2, 4 and 8", in.Name, pos, op.Scale)
	}
	return op.Index, op.Scale, nil
}

// amd64MemBytes encodes one validated memory position: the plain
// base-plus-displacement form, the scaled index over it, the RIP-relative
// form, the baseless absolute and index-only forms, and the broadcast bit
// over any of them, each an additive layer on the same compressed
// displacement semantics, the factor read off the entry and the operand's
// spelling together; the RIP-relative form reads no disp8 at all, its
// displacement disp32 whether written or not.  The operand must have passed
// amd64Memory's kind gate, which the encode paths reach only at the entry's
// Mem position.
func (in ExtInstr) amd64MemBytes(b []byte, dest, vvvv int, op ExtOperand, pos int, probe bool) ([]byte, error) {
	base, disp, err := in.amd64MemorySpan(op, pos, 15, probe)
	if err != nil {
		return nil, err
	}
	if base == ExtRipBase {
		if probe {
			return nil, nil
		}
		out := amd64EncodeRip(b, dest, vvvv, disp)
		if op.Broadcast {
			out[3] |= 0x10
		}
		return out, nil
	}
	if base == ExtBaseless {
		index := -1
		scale := 1
		if op.HasIndex {
			index, scale, err = in.amd64IndexSpan(op, pos, 15, probe)
			if err != nil {
				return nil, err
			}
		}
		if probe {
			return nil, nil
		}
		out := amd64EncodeBaseless(b, dest, vvvv, index, scale, disp)
		if op.Broadcast {
			out[3] |= 0x10
		}
		return out, nil
	}
	factor := in.DispFactor(op.Broadcast)
	if op.HasIndex {
		index, scale, err := in.amd64IndexSpan(op, pos, 15, probe)
		if err != nil {
			return nil, err
		}
		if probe {
			return nil, nil
		}
		out := amd64EncodeScaledMemory(b, dest, vvvv, base, index, scale, disp, factor)
		if op.Broadcast {
			out[3] |= 0x10
		}
		return out, nil
	}
	if op.Broadcast {
		if probe {
			return nil, nil
		}
		return amd64EncodeBroadcast(b, dest, vvvv, base, disp, factor), nil
	}
	if probe {
		return nil, nil
	}
	return amd64EncodeMemory(b, dest, vvvv, base, disp, factor), nil
}

// amd64VexMemBytes encodes one validated memory position of a VEX entry:
// the plain base-plus-displacement form, the scaled index over it, the
// RIP-relative form and the baseless absolute and index-only forms, the
// layers amd64MemBytes lays over the EVEX words.  The broadcast spelling is
// refused upstream: the entry carries no Bcast, which amd64Memory rejects.
func (in ExtInstr) amd64VexMemBytes(b []byte, dest, vvvv int, op ExtOperand, pos int, probe bool) ([]byte, error) {
	base, disp, err := in.amd64MemorySpan(op, pos, 15, probe)
	if err != nil {
		return nil, err
	}
	if base == ExtRipBase {
		if probe {
			return nil, nil
		}
		return amd64EncodeVexRip(b, dest, vvvv, disp), nil
	}
	if base == ExtBaseless {
		index := -1
		scale := 1
		if op.HasIndex {
			index, scale, err = in.amd64IndexSpan(op, pos, 15, probe)
			if err != nil {
				return nil, err
			}
		}
		if probe {
			return nil, nil
		}
		return amd64EncodeVexBaseless(b, dest, vvvv, index, scale, disp), nil
	}
	if op.HasIndex {
		index, scale, err := in.amd64IndexSpan(op, pos, 15, probe)
		if err != nil {
			return nil, err
		}
		if probe {
			return nil, nil
		}
		return amd64EncodeVexScaledMemory(b, dest, vvvv, base, index, scale, disp), nil
	}
	if probe {
		return nil, nil
	}
	return amd64EncodeVexMemory(b, dest, vvvv, base, disp), nil
}

// The legacy-prefixed 0F38 words, the layer's third template family beside
// the EVEX and VEX rows.  A legacy template carries six bytes: the REX slot
// in byte zero holds the row's own W demand (a fixed fact of the family, the
// word having no W bit of its own to read) and the mandatory legacy prefix
// in byte one (66, F2, F3, or zero where the manual spells NP); bytes two
// through five lay the 0F 38 escape, the opcode and the ModR/M with every
// register-derived bit zero.  The emitted word places the legacy prefix
// first, the REX byte after it and the escape third, the order the SDM's
// prefix notation spells and both the toolchain and GNU as lay down, and no
// compressed displacement exists on the class: the memory operands keep the
// classic amd64DispTail choices every VEX word takes.

// amd64LegacyW reads the REX.W demand off a legacy template: the bit rides
// the template's REX slot, byte zero, where the emitted REX byte carries it
// once the register-derived bits join in.
func amd64LegacyW(b []byte) bool { return b[0]&0x08 != 0 }

// amd64EncodeLegacyHead lays the fixed head of a legacy 0F38 word: the
// mandatory prefix of byte one, skipped where the row carries none, then the
// REX byte the row's W demand and the registers' high bits build.  reg rides
// the ModR/M reg field with bit three in REX.R, the memory base's bit three
// in REX.B and the scaled index's in REX.X; index and base pass -1 where the
// form has none, the baseless shape leaving REX.B clear the way the absent
// base leaves it.  The REX byte itself is laid only when one of its bits is
// set: a bare 0x40 names nothing, and neither GNU as nor the toolchain
// spells it.  The ModR/M byte keeps the template's mod 11 with the register
// fields zero; the memory encoders lay their own over it.
func amd64EncodeLegacyHead(b []byte, reg, index, base int) []byte {
	head := make([]byte, 0, 12) // slack: a displacement tail and a SIB byte ride the same buffer
	if b[1] != 0 {
		head = append(head, b[1])
	}
	rex := b[0] & 0x08
	if reg&8 != 0 {
		rex |= 0x04
	}
	if index >= 0 && index&8 != 0 {
		rex |= 0x02
	}
	if base >= 0 && base&8 != 0 {
		rex |= 0x01
	}
	if rex != 0 {
		head = append(head, 0x40|rex)
	}
	return append(head, b[2], b[3], b[4], b[5])
}

// amd64EncodeLegacyMemory returns the legacy template with a base-relative
// memory operand filled in: the base rides the r/m field with bit three in
// REX.B, and the mod bits and displacement bytes follow the classic choices
// amd64DispTail makes, the ones no legacy word scales.  The operand must
// have passed amd64Memory first.
func amd64EncodeLegacyMemory(b []byte, reg, base int, disp int64) []byte {
	out := amd64EncodeLegacyHead(b, reg, -1, base)
	rm := base & 7
	mod, val, n := amd64DispTail(disp, rm == 5)
	out[len(out)-1] = mod<<6 | byte(reg&7)<<3 | byte(rm)
	if rm == 4 {
		// RSP and R12 need the SIB byte: no index, base 100.
		out = append(out, 0x24)
	}
	return amd64AppendDisp(out, val, n)
}

// amd64EncodeLegacyScaledMemory returns the legacy template with a
// base-plus-scaled-index memory operand filled in: the SIB byte follows the
// ModR/M and carries the scale field, the index and the base, whose number
// rides the r/m field as 100, with the index's bit three in REX.X.  The
// displacement choices stay the classic ones, with the RBP and R13 bases
// keeping their forced displacement.
func amd64EncodeLegacyScaledMemory(b []byte, reg, base, index, scale int, disp int64) []byte {
	out := amd64EncodeLegacyHead(b, reg, index, base)
	rm := base & 7
	mod, val, n := amd64DispTail(disp, rm == 5)
	out[len(out)-1] = mod<<6 | byte(reg&7)<<3 | 4
	out = append(out, amd64Sib(rm, index, scale))
	return amd64AppendDisp(out, val, n)
}

// amd64EncodeLegacyRip returns the legacy template with the RIP-relative
// memory operand filled in: mod 00, r/m 101, no SIB byte and the displacement
// as disp32.  The operand must have passed amd64Memory with the RIP base.
func amd64EncodeLegacyRip(b []byte, reg int, disp int64) []byte {
	out := amd64EncodeLegacyHead(b, reg, -1, -1)
	out[len(out)-1] = byte(reg&7)<<3 | 5
	return append(out, byte(disp), byte(disp>>8), byte(disp>>16), byte(disp>>24))
}

// amd64EncodeLegacyBaseless returns the legacy template with a baseless
// memory operand filled in: the absolute address and the index-only form,
// whose ModR/M is mod 00, r/m 100 and whose SIB byte carries the optional
// scaled index over base field 101, which forces the displacement to disp32
// whether written or not.  The operand must have passed amd64Memory with the
// baseless base.
func amd64EncodeLegacyBaseless(b []byte, reg, index, scale int, disp int64) []byte {
	out := amd64EncodeLegacyHead(b, reg, index, -1)
	sib := byte(0x25)
	if index >= 0 {
		sib = amd64Sib(5, index, scale)
	}
	out[len(out)-1] = byte(reg&7)<<3 | 4
	return append(out, sib, byte(disp), byte(disp>>8), byte(disp>>16), byte(disp>>24))
}

// amd64LegacyMemBytes encodes one validated memory position of a legacy row:
// the plain base-plus-displacement form, the scaled index over it, the
// RIP-relative form and the baseless absolute and index-only forms, the
// layers amd64MemBytes lays over the EVEX words at the classic displacement
// choices.  The broadcast spelling is refused upstream: the entry carries no
// Bcast, which amd64Memory rejects.
func (in ExtInstr) amd64LegacyMemBytes(b []byte, reg int, op ExtOperand, pos int, probe bool) ([]byte, error) {
	base, disp, err := in.amd64MemorySpan(op, pos, 15, probe)
	if err != nil {
		return nil, err
	}
	if base == ExtRipBase {
		if probe {
			return nil, nil
		}
		return amd64EncodeLegacyRip(b, reg, disp), nil
	}
	if base == ExtBaseless {
		index := -1
		scale := 1
		if op.HasIndex {
			index, scale, err = in.amd64IndexSpan(op, pos, 15, probe)
			if err != nil {
				return nil, err
			}
		}
		if probe {
			return nil, nil
		}
		return amd64EncodeLegacyBaseless(b, reg, index, scale, disp), nil
	}
	if op.HasIndex {
		index, scale, err := in.amd64IndexSpan(op, pos, 15, probe)
		if err != nil {
			return nil, err
		}
		if probe {
			return nil, nil
		}
		return amd64EncodeLegacyScaledMemory(b, reg, base, index, scale, disp), nil
	}
	if probe {
		return nil, nil
	}
	return amd64EncodeLegacyMemory(b, reg, base, disp), nil
}

// The APX EVEX general-register stores.  APX re-encodes the CET
// shadow-stack writes WRSSD, WRSSQ and their user-space twins WRUSSD and
// WRUSSQ over EVEX map 4, the words that reach the high sixteen general
// registers.  Their bit layout is the GNU assembler's own, measured on as
// 2.46.1 under -march=corei7+shstk+apx_f (2026-10-29): the stored register
// rides the ModR/M reg field with bit three in R bar and bit four in R bar
// prime, the map nibble and the raw base bit four live in byte one, the
// base bit three in B bar and the index bit three in X bar as on every
// EVEX word, the index bit four rides byte two inverted where the vector
// rows name their absent vvvv, and byte three carries the single fixed
// bit 0x08, the V prime bar of a vvvv no operand ever fills.  The word
// takes no write mask, no broadcast and no rounding, and its displacement
// keeps the classic bands no compressed form scales: GNU as lays 0x80 as a
// raw disp8, never as a quotient (measured beside the vector rows, whose
// same displacement divides).  As the legacy family before it, the word
// demands the register width its mnemonic names: the d forms ride W0, the
// q forms W1 (wrssq %r16d refuses "operand size mismatch", measured).
// When an operand fits the legacy spelling GNU as emits the legacy word;
// the high register, base or index forces EVEX, and the table order below
// lays that split: the legacy rows stand first and answer everything they
// can encode, the EVEX rows take what they refuse.

// amd64ApxGpr checks the stored general register of an APX EVEX word: the
// W bit of byte two picks the 32-bit or the 64-bit spelling the way
// amd64Gpr reads it, and the register runs 0..31, the R bar prime bit the
// APX family adds reaching the high sixteen.
func (in ExtInstr) amd64ApxGpr(op ExtOperand, pos int, probe bool) error {
	want := ExtR32
	if in.Bytes[2]&0x80 != 0 {
		want = ExtR64
	}
	if op.Kind != want {
		if probe {
			return errRowDeclined
		}
		return errorf("%s: operand %d wants a %s, got %s", in.Name, pos, want, op.Kind)
	}
	return in.amd64PlainReg(op, 31, pos, probe)
}

// amd64EncodeApxHead lays the APX EVEX plumbing of a general-register
// store into the template: the register's bits three and four complement
// into R bar and R bar prime, the base's bit three into B bar and its bit
// four raw into B bar prime at byte one's bit three, the index's bit three
// into X bar and its bit four complemented into byte two, where the vector
// rows leave their absent vvvv.  The absent base or index leaves its bits
// set, the way the vector forms spell the register that is not there.
func amd64EncodeApxHead(b []byte, gpr, base, index int) []byte {
	out := make([]byte, len(b), len(b)+6) // slack: a displacement tail and an imm8 ride the same buffer
	copy(out, b)
	rBar, xBar, bBar, rPrimeBar := 1, 1, 1, 1
	if gpr&8 != 0 {
		rBar = 0
	}
	if gpr&16 != 0 {
		rPrimeBar = 0
	}
	if base >= 0 && base&8 != 0 {
		bBar = 0
	}
	if index >= 0 && index&8 != 0 {
		xBar = 0
	}
	out[1] |= byte(rBar<<7 | xBar<<6 | bBar<<5 | rPrimeBar<<4)
	if base >= 0 && base&16 != 0 {
		out[1] |= 0x08
	}
	out[2] |= 0x78
	if index >= 0 && index&16 != 0 {
		out[2] &^= 0x04
	}
	out[3] |= 0x08
	return out
}

// amd64EncodeApxMemory fills the plain base-relative shape: the base rides
// the r/m field, the ModR/M mod bits and displacement bytes follow the
// classic choices amd64DispTail makes, RBP and R13 forcing their zero
// displacement and RSP and R12 the SIB byte 0x24 over no index.
func amd64EncodeApxMemory(b []byte, gpr, base int, disp int64) []byte {
	out := amd64EncodeApxHead(b, gpr, base, -1)
	rm := base & 7
	mod, val, n := amd64DispTail(disp, rm == 5)
	out[5] = mod<<6 | byte(gpr&7)<<3 | byte(rm)
	if rm == 4 {
		out = append(out, 0x24)
	}
	return amd64AppendDisp(out, val, n)
}

// amd64EncodeApxScaledMemory fills the base-plus-scaled-index shape: the
// SIB byte carries the scale, the index and the base as amd64Sib lays
// them, with the base's bits in B bar and B bar prime and the index's in X
// bar and byte two, and the RBP and R13 bases keeping the forced
// displacement that names them at all under a SIB byte.
func amd64EncodeApxScaledMemory(b []byte, gpr, base, index, scale int, disp int64) []byte {
	out := amd64EncodeApxHead(b, gpr, base, index)
	rm := base & 7
	mod, val, n := amd64DispTail(disp, rm == 5)
	out[5] = mod<<6 | byte(gpr&7)<<3 | 4
	out = append(out, amd64Sib(rm, index, scale))
	return amd64AppendDisp(out, val, n)
}

// amd64EncodeApxRip fills the RIP-relative shape: mod 00, r/m 101, no SIB
// byte and the displacement as disp32, the base absent and its bits with
// it, exactly as the legacy family spells the form.
func amd64EncodeApxRip(b []byte, gpr int, disp int64) []byte {
	out := amd64EncodeApxHead(b, gpr, -1, -1)
	out[5] = byte(gpr&7)<<3 | 5
	return append(out, byte(disp), byte(disp>>8), byte(disp>>16), byte(disp>>24))
}

// amd64EncodeApxBaseless fills the baseless absolute and index-only shapes:
// mod 00, r/m 100, the SIB base field 101 under it forcing the displacement
// to disp32, and the index, where the spelling carries one, extended by the
// same X bar bits as over a base.
func amd64EncodeApxBaseless(b []byte, gpr, index, scale int, disp int64) []byte {
	out := amd64EncodeApxHead(b, gpr, -1, index)
	sib := byte(0x25)
	if index >= 0 {
		sib = amd64Sib(5, index, scale)
	}
	out[5] = byte(gpr&7)<<3 | 4
	return append(out, sib, byte(disp), byte(disp>>8), byte(disp>>16), byte(disp>>24))
}

// amd64ApxMemBytes encodes one memory position of an APX EVEX word: the
// four shapes amd64LegacyMemBytes lays for the legacy family, widened to
// the base and index span 0-31 the B bar prime and byte-two bits carry.
// The broadcast and every decoration the position cannot spell are refused
// by the shared validator; the displacement keeps the classic bands.
func (in ExtInstr) amd64ApxMemBytes(gpr int, op ExtOperand, pos int, probe bool) ([]byte, error) {
	base, disp, err := in.amd64MemorySpan(op, pos, 31, probe)
	if err != nil {
		return nil, err
	}
	if base == ExtRipBase {
		if probe {
			return nil, nil
		}
		return amd64EncodeApxRip(in.Bytes, gpr, disp), nil
	}
	if base == ExtBaseless {
		index := -1
		scale := 1
		if op.HasIndex {
			index, scale, err = in.amd64IndexSpan(op, pos, 31, probe)
			if err != nil {
				return nil, err
			}
		}
		if probe {
			return nil, nil
		}
		return amd64EncodeApxBaseless(in.Bytes, gpr, index, scale, disp), nil
	}
	if op.HasIndex {
		index, scale, err := in.amd64IndexSpan(op, pos, 31, probe)
		if err != nil {
			return nil, err
		}
		if probe {
			return nil, nil
		}
		return amd64EncodeApxScaledMemory(in.Bytes, gpr, base, index, scale, disp), nil
	}
	if probe {
		return nil, nil
	}
	return amd64EncodeApxMemory(in.Bytes, gpr, base, disp), nil
}

// encodeAmdEvexGprMem fills the APX EVEX general-register store: the
// stored register first, the mandatory memory destination behind it, the
// width the row's W bit names and the spans the prime bits reach.  A
// register form (a mod 11 ModR/M) is no spelling of the family: the shadow
// stack lives in memory, and the register operand of the legacy words
// sits in the ModR/M reg field alone, which nothing here reads back as a
// second register.
func (in ExtInstr) encodeAmdEvexGprMem(ops []ExtOperand, probe bool) ([]byte, error) {
	if err := in.amd64ApxGpr(ops[0], 1, probe); err != nil {
		return nil, err
	}
	return in.amd64ApxMemBytes(ops[0].Reg, ops[1], 2, probe)
}

// apxScalarGpr checks the general-register position of the flag-suppressed
// arithmetic: the mnemonic names the width, as it does on every legacy ALU
// spelling, so either register class the names arrive in reads, the number
// alone mattering.  The register spans run 0-31, the prime bits the EVEX
// word carries.
func (in ExtInstr) apxScalarGpr(op ExtOperand, pos int, probe bool) error {
	if op.Kind != ExtR32 && op.Kind != ExtR64 && op.Kind != ExtR16 {
		if probe {
			return errRowDeclined
		}
		return errorf("%s: operand %d wants a general register, got %s", in.Name, pos, op.Kind)
	}
	return in.amd64PlainReg(op, 31, pos, probe)
}

// amd64EncodeApxNfHead lays the EVEX plumbing of an APX scalar word into a
// copy of the template: the reg-slot operand's bits three and four inverted
// into R bar and R bar prime, the r/m operand's bit three inverted into B
// bar and its bit four raw into byte one's bit three, the absent vvvv's
// complement into byte two beside the map, W and pp the template carries,
// and the idle V prime bar into byte three.  The ModR/M keeps the template's
// mod 11 and takes the two register fields.  The memory shapes reach this
// through amd64ApxMemBytes, whose head lays the same bits beside a base and
// an index; the bits the two spellings share, the flag suppression, the new
// data destination and the vvvv destination, are patched over the laid word
// by the calls below, never here.
func amd64EncodeApxNfHead(b []byte, reg, rm int) []byte {
	out := make([]byte, len(b), len(b)+6)
	copy(out, b)
	rBar, rPrimeBar, bBar := 1, 1, 1
	if reg&8 != 0 {
		rBar = 0
	}
	if reg&16 != 0 {
		rPrimeBar = 0
	}
	if rm&8 != 0 {
		bBar = 0
	}
	out[1] |= byte(rBar<<7 | 1<<6 | bBar<<5 | rPrimeBar<<4)
	if rm&16 != 0 {
		out[1] |= 0x08
	}
	out[2] |= 0x78
	out[3] |= 0x08
	out[5] |= byte((reg&7)<<3 | rm&7)
	return out
}

// amd64ApplyApxNf lays the flag-suppression bit, EVEX.NF, onto a word the
// head functions have laid.
func amd64ApplyApxNf(b []byte) { b[3] |= 0x04 }

// amd64ApplyApxNdd lays the new data destination: EVEX.ND names the form,
// the destination register reaches the complement of EVEX.vvvv beside its
// fifth bit in EVEX.V bar prime, and the r/m read stays what the legacy
// direction left it.  The vvvv field and the idle complement the head laid
// are rewritten, never merged, so the laid word is the oracle's word.
func amd64ApplyApxNdd(b []byte, dest int) {
	b[3] |= 0x10
	b[2] = b[2]&^byte(0x78) | byte((15-(dest&15))<<3)
	b[3] &^= 0x08
	if dest&16 == 0 {
		b[3] |= 0x08
	}
}

// apxNF checks the flag-suppression decoration: the destination position
// (one-based) must carry the .NF spelling, every other operand must not.
// A row of the APX family exists only as the flag-suppressed word, so an
// unsuppressed statement declines and the scalar paths answer for it.
func (in ExtInstr) apxNF(ops []ExtOperand, destPos int, probe bool) error {
	for i, op := range ops {
		want := i == destPos-1
		if op.NoFlags != want {
			if probe {
				return errRowDeclined
			}
			if want {
				return errorf("%s: operand %d carries the flags, the APX word is the flag-suppressed form", in.Name, i+1)
			}
			return errorf("%s: operand %d carries the .NF suppression, the position takes none", in.Name, i+1)
		}
	}
	return nil
}

// apxImmRange settles the immediate of the flag-suppressed arithmetic
// against the opcode the row's template names: the 83 word takes the values
// an imm8 holds after the 32-bit fold the assembler reads the spelling at,
// the 81 word every value the 32-bit field carries and none the imm8 fits,
// the choice GNU as 2.46.1 measures (measured 2026-10-31: add ebx, 7 laid
// 83 c3 07, add ebx, 128 laid 81 c3 80 00 00 00, add ebx, 0xffffffff folded
// to the imm8's -1, add ebx, 0x80000000 laid 81 beside the sign wrap).  A
// value outside the field declines the row whatever its sign.
func (in ExtInstr) apxImmRange(v int64, probe bool) (imm8 bool, err error) {
	if v < -0x8000_0000 || v > 0xFFFF_FFFF {
		if probe {
			return false, errRowDeclined
		}
		return false, errorf("%s: the immediate %d does not fit the 32-bit field the APX arithmetic reads", in.Name, v)
	}
	folded := int64(int32(uint32(v)))
	if folded >= -128 && folded <= 127 {
		if in.Bytes[4] != 0x83 {
			if probe {
				return false, errRowDeclined
			}
			return false, errorf("%s: the immediate %d fits the imm8 word, the row spells the imm32 one", in.Name, folded)
		}
		return true, nil
	}
	if in.Bytes[4] != 0x81 {
		if probe {
			return false, errRowDeclined
		}
		return false, errorf("%s: the immediate %d does not fit the imm8 word, the row spells the imm8 one", in.Name, folded)
	}
	return false, nil
}

// amd64ApxRm lays the r/m position of an APX scalar word, the operand a
// register (the mod 11 form, its width and span checked here) or memory
// (the classic displacement bands and the SIB shapes the head of the WRSS
// family already lays for bases and indices 0-31).  reg is the number
// riding the ModR/M reg field, 0 where the row's slash stands there.
func (in ExtInstr) amd64ApxRm(op ExtOperand, reg, pos int, probe bool) ([]byte, error) {
	if op.Kind != ExtMem {
		if err := in.apxScalarGpr(op, pos, probe); err != nil {
			return nil, err
		}
		if probe {
			return nil, nil
		}
		return amd64EncodeApxNfHead(in.Bytes, reg, op.Reg), nil
	}
	return in.amd64ApxMemBytes(reg, op, pos, probe)
}

// encodeAmdApxSrcRm fills the flag-suppressed two-operand arithmetic the
// ModR/M reg field reads as the source: the source register first, the
// destination (register or memory) behind it, the width the row's W bit
// names.  The destination carries the .NF spelling.
func (in ExtInstr) encodeAmdApxSrcRm(ops []ExtOperand, probe bool) ([]byte, error) {
	if err := in.apxNF(ops, 2, probe); err != nil {
		return nil, err
	}
	if err := in.apxScalarGpr(ops[0], 1, probe); err != nil {
		return nil, err
	}
	out, err := in.amd64ApxRm(ops[1], ops[0].Reg, 2, probe)
	if err != nil || probe {
		return out, err
	}
	if out == nil {
		return nil, nil
	}
	amd64ApplyApxNf(out)
	return out, nil
}

// encodeAmdApxRmDest fills the APX two-operand form the ModR/M reg field
// reads as the destination: the source (register or memory) first, the
// destination behind it, the width the row's W bit names.  The 03
// arithmetic rides this with a memory source only the legacy words read
// in this direction, and the LZCNT class spells its whole family on it.
func (in ExtInstr) encodeAmdApxRmDest(ops []ExtOperand, probe bool) ([]byte, error) {
	if err := in.apxNF(ops, 2, probe); err != nil {
		return nil, err
	}
	if err := in.apxScalarGpr(ops[1], 2, probe); err != nil {
		return nil, err
	}
	out, err := in.amd64ApxRm(ops[0], ops[1].Reg, 1, probe)
	if err != nil || probe {
		return out, err
	}
	if out == nil {
		return nil, nil
	}
	amd64ApplyApxNf(out)
	return out, nil
}

// encodeAmdApxImmRm fills the flag-suppressed immediate arithmetic: the
// immediate first, the destination (register or memory) behind it, the
// slash the template's ModR/M names in the reg field and the width the
// row's W bit names.  The imm8 and imm32 words split by value the way the
// assembler measures the split.
func (in ExtInstr) encodeAmdApxImmRm(ops []ExtOperand, probe bool) ([]byte, error) {
	if err := in.apxNF(ops, 2, probe); err != nil {
		return nil, err
	}
	if ops[0].Kind != ExtImm {
		if probe {
			return nil, errRowDeclined
		}
		return nil, errorf("%s: operand %d wants an immediate, got %s", in.Name, 1, ops[0].Kind)
	}
	narrow, err := in.apxImmRange(ops[0].Imm, probe)
	if err != nil {
		return nil, err
	}
	out, err := in.amd64ApxRm(ops[1], 0, 2, probe)
	if err != nil || probe {
		return out, err
	}
	if out == nil {
		return nil, nil
	}
	amd64ApplyApxNf(out)
	v := ops[0].Imm
	if narrow {
		return append(out, byte(v)), nil
	}
	u := uint32(v)
	return append(out, byte(u), byte(u>>8), byte(u>>16), byte(u>>24)), nil
}

// encodeAmdApxRm fills the flag-suppressed one-operand form, the INC and
// DEC class: the operand rides the r/m field, register or memory, under the
// slash the template's ModR/M names, and carries the .NF spelling.
func (in ExtInstr) encodeAmdApxRm(ops []ExtOperand, probe bool) ([]byte, error) {
	if err := in.apxNF(ops, 1, probe); err != nil {
		return nil, err
	}
	out, err := in.amd64ApxRm(ops[0], 0, 1, probe)
	if err != nil || probe {
		return out, err
	}
	if out == nil {
		return nil, nil
	}
	amd64ApplyApxNf(out)
	return out, nil
}

// encodeAmdApxVvvvDest fills the APX three-operand form with the new data
// destination: the first source rides the ModR/M reg field, the second the
// r/m field, register or memory, and the destination reaches EVEX.vvvv
// under EVEX.ND.  The last operand carries the .NF spelling.
func (in ExtInstr) encodeAmdApxVvvvDest(ops []ExtOperand, probe bool) ([]byte, error) {
	if err := in.apxNF(ops, 3, probe); err != nil {
		return nil, err
	}
	if err := in.apxScalarGpr(ops[0], 1, probe); err != nil {
		return nil, err
	}
	if err := in.apxScalarGpr(ops[2], 3, probe); err != nil {
		return nil, err
	}
	out, err := in.amd64ApxRm(ops[1], ops[0].Reg, 2, probe)
	if err != nil || probe {
		return out, err
	}
	if out == nil {
		return nil, nil
	}
	amd64ApplyApxNf(out)
	amd64ApplyApxNdd(out, ops[2].Reg)
	return out, nil
}

// apxPlainNdd checks the decoration of the plain new-data-destination
// words: EVEX.ND rides the row and EVEX.NF stays clear, so no operand may
// carry the .NF spelling.  A suppressed statement is the flag-suppressed
// family's, never this row's, and it declines to the scalar paths or to
// the NF row that takes the shape.
func (in ExtInstr) apxPlainNdd(ops []ExtOperand, probe bool) error {
	for i, op := range ops {
		if op.NoFlags {
			if probe {
				return errRowDeclined
			}
			return errorf("%s: operand %d carries the .NF suppression, the plain new-data-destination word lays none", in.Name, i+1)
		}
	}
	return nil
}

// encodeAmdApxNddSrcRm fills the plain new-data-destination form of the
// direction that reads the first source in the ModR/M reg field: the
// source register, the second source in the r/m field, register or
// memory, and the destination in EVEX.vvvv beside EVEX.ND, the
// suppression clear.  SUBL CX, (BX), AX shape.
func (in ExtInstr) encodeAmdApxNddSrcRm(ops []ExtOperand, probe bool) ([]byte, error) {
	if err := in.apxPlainNdd(ops, probe); err != nil {
		return nil, err
	}
	if err := in.apxScalarGpr(ops[0], 1, probe); err != nil {
		return nil, err
	}
	if err := in.apxScalarGpr(ops[2], 3, probe); err != nil {
		return nil, err
	}
	out, err := in.amd64ApxRm(ops[1], ops[0].Reg, 2, probe)
	if err != nil || probe {
		return out, err
	}
	if out == nil {
		return nil, nil
	}
	amd64ApplyApxNdd(out, ops[2].Reg)
	return out, nil
}

// encodeAmdApxNddRmSrc fills the plain new-data-destination form that
// reads the first source in the r/m field and the second in the ModR/M
// reg field: the 03 and 2B arithmetic, the 0F AF multiply and the 0F 44
// conditional move take this direction, the destination reaching
// EVEX.vvvv beside EVEX.ND.  IMULL (BX), AX, CX shape.
func (in ExtInstr) encodeAmdApxNddRmSrc(ops []ExtOperand, probe bool) ([]byte, error) {
	if err := in.apxPlainNdd(ops, probe); err != nil {
		return nil, err
	}
	if err := in.apxScalarGpr(ops[1], 2, probe); err != nil {
		return nil, err
	}
	if err := in.apxScalarGpr(ops[2], 3, probe); err != nil {
		return nil, err
	}
	out, err := in.amd64ApxRm(ops[0], ops[1].Reg, 1, probe)
	if err != nil || probe {
		return out, err
	}
	if out == nil {
		return nil, nil
	}
	amd64ApplyApxNdd(out, ops[2].Reg)
	return out, nil
}

// encodeAmdApxNddImmRm fills the plain new-data-destination immediate
// arithmetic: the immediate first, the r/m operand under the slash the
// row names in its ApxSlash (the add on /0, the sub on /5, as GNU as
// 2.46.1 lays them, measured 2026-10-31), the destination in EVEX.vvvv, the imm8 and
// imm32 words split at the fold the assembler reads.
// ADDL $7, (BX), AX shape.
func (in ExtInstr) encodeAmdApxNddImmRm(ops []ExtOperand, probe bool) ([]byte, error) {
	if err := in.apxPlainNdd(ops, probe); err != nil {
		return nil, err
	}
	if ops[0].Kind != ExtImm {
		if probe {
			return nil, errRowDeclined
		}
		return nil, errorf("%s: operand %d wants an immediate, got %s", in.Name, 1, ops[0].Kind)
	}
	if err := in.apxScalarGpr(ops[2], 3, probe); err != nil {
		return nil, err
	}
	narrow, err := in.apxImmRange(ops[0].Imm, probe)
	if err != nil {
		return nil, err
	}
	out, err := in.amd64ApxRm(ops[1], in.ApxSlash, 2, probe)
	if err != nil || probe {
		return out, err
	}
	if out == nil {
		return nil, nil
	}
	amd64ApplyApxNdd(out, ops[2].Reg)
	v := ops[0].Imm
	if narrow {
		return append(out, byte(v)), nil
	}
	u := uint32(v)
	return append(out, byte(u), byte(u>>8), byte(u>>16), byte(u>>24)), nil
}

// encodeAmdApxNddRm fills the plain new-data-destination one-source form:
// the operand rides the r/m field under the slash the row names and the
// destination reaches EVEX.vvvv beside EVEX.ND, the INC and NEG
// class promoted by the new destination.  INCQ AX, BX shape.
func (in ExtInstr) encodeAmdApxNddRm(ops []ExtOperand, probe bool) ([]byte, error) {
	if err := in.apxPlainNdd(ops, probe); err != nil {
		return nil, err
	}
	if err := in.apxScalarGpr(ops[1], 2, probe); err != nil {
		return nil, err
	}
	out, err := in.amd64ApxRm(ops[0], in.ApxSlash, 1, probe)
	if err != nil || probe {
		return out, err
	}
	if out == nil {
		return nil, nil
	}
	amd64ApplyApxNdd(out, ops[1].Reg)
	return out, nil
}

// encodeAmdApxNddCount fills the plain new-data-destination rotate whose
// count stays in CL: the first operand names the count and reaches no
// field of the word, the source rides the r/m field under the slash the
// row names and the destination EVEX.vvvv beside EVEX.ND.  The
// oracle measures the count as the CL and CX spellings alone: ror %dl,
// %edx, %ebx and ror %ecx, %edx, %ebx answer "operand type mismatch for
// `ror'" (GNU as 2.46.1, measured 2026-10-31), and the house byte
// spelling CL converts to no register operand at all, so the row reads
// the 16-bit CX naming the number 1 and declines every other count
// naming.  RORL CX, DX, BX shape.
func (in ExtInstr) encodeAmdApxNddCount(ops []ExtOperand, probe bool) ([]byte, error) {
	if err := in.apxPlainNdd(ops, probe); err != nil {
		return nil, err
	}
	if ops[0].Kind != ExtR16 || ops[0].Reg != 1 {
		if probe {
			return nil, errRowDeclined
		}
		return nil, errorf("%s: operand 1 spells the rotate count as %s, the word takes it in CL alone", in.Name, ops[0].Kind)
	}
	if err := in.apxScalarGpr(ops[2], 3, probe); err != nil {
		return nil, err
	}
	out, err := in.amd64ApxRm(ops[1], in.ApxSlash, 2, probe)
	if err != nil || probe {
		return out, err
	}
	if out == nil {
		return nil, nil
	}
	amd64ApplyApxNdd(out, ops[2].Reg)
	return out, nil
}

// amd64WriteMask lifts the decorations off a destination operand: the
// returned copy carries the register bits alone, while the mask register,
// the zeroing flag and the rounding control come back beside it.  K0 never
// masks, zeroing is valid only beside a mask, and an entry whose destination
// takes neither decoration refuses the spellings outright, so nothing
// arrives at the encoding half-claimed.  The rounding decoration is
// validated against the entry's capability: an entry that carries neither
// Er nor Sae takes none, an Er entry demands one of the four modes, and an
// entry that suppresses exceptions alone takes .SAE and refuses every
// mode, the split the manual's two decoration classes draw.
func (in ExtInstr) amd64WriteMask(op ExtOperand, pos int, probe bool) (ExtOperand, int, bool, ExtRounding, error) {
	stripped := op
	stripped.Mask, stripped.HasMask, stripped.Zeroing = 0, false, false
	round := op.Round
	stripped.Round = ExtRoundNone
	if !op.HasMask && !op.Zeroing && round == ExtRoundNone {
		return stripped, 0, false, ExtRoundNone, nil
	}
	if op.HasMask || op.Zeroing {
		if !in.Mask {
			if probe {
				return stripped, 0, false, round, errRowDeclined
			}
			return stripped, 0, false, round, errorf("%s: operand %d carries a write mask, the entry's destination takes none", in.Name, pos)
		}
		if !op.HasMask {
			if probe {
				return stripped, 0, false, round, errRowDeclined
			}
			return stripped, 0, false, round, errorf("%s: operand %d carries zeroing without a write mask", in.Name, pos)
		}
		if op.Mask < 1 || op.Mask > 7 {
			if probe {
				return stripped, 0, false, round, errRowDeclined
			}
			return stripped, 0, false, round, errorf("%s: operand %d names write mask k%d, outside the masking registers k1-k7", in.Name, pos, op.Mask)
		}
	}
	if round != ExtRoundNone {
		if !in.Er && !in.Sae {
			if probe {
				return stripped, 0, false, round, errRowDeclined
			}
			return stripped, 0, false, round, errorf("%s: operand %d carries a rounding control, the entry's destination takes none", in.Name, pos)
		}
		if in.Sae && round != ExtRoundSAE {
			if probe {
				return stripped, 0, false, round, errRowDeclined
			}
			return stripped, 0, false, round, errorf("%s: operand %d names the rounding mode %s, the entry suppresses exceptions alone and takes .SAE", in.Name, pos, round)
		}
		if in.Er && round == ExtRoundSAE {
			if probe {
				return stripped, 0, false, round, errRowDeclined
			}
			return stripped, 0, false, round, errorf("%s: operand %d spells .SAE without a mode, the embedded rounding wants .RNE, .RTZ, .RDN or .RUP", in.Name, pos)
		}
	}
	return stripped, op.Mask, op.Zeroing, round, nil
}

// amd64ApplyRounding lays the validated rounding decoration into the encoded
// word: EVEX.b, bit four of byte three, selects the rounding context, and
// EVEX.RC, the L'L bits, names the mode.  The L'L bits the template carries
// are cleared, because a word with an embedded rounding mode has no vector
// length of its own to spell; the write mask keeps its bits under the
// decoration, EVEX.aaa and EVEX.z untouched.  An undecorated destination
// leaves the word alone: its L'L carries the vector length.
func amd64ApplyRounding(b []byte, mode ExtRounding) {
	if mode == ExtRoundNone {
		return
	}
	b[3] &^= 0x60
	b[3] |= 0x10
	b[3] |= amd64RoundingBits(mode) << 5
}

// amd64ApplyMask lays the validated write mask into the encoded word:
// EVEX.aaa, bits two through nought of byte three, carries the masking
// register and EVEX.z, bit seven, the zeroing flag.  An unmasked destination
// leaves the bits the template carries, which the template integrity keeps
// zero.
func amd64ApplyMask(b []byte, mask int, zeroing bool) {
	if mask > 0 {
		b[3] |= byte(mask)
	}
	if zeroing {
		b[3] |= 0x80
	}
}

// amd64PlainReg checks the invariants every amd64 register operand carries:
// no arm64 arrangement, no predicate qualifier, and a register number inside
// the class the instruction encodes.  A broadcast spelling names a memory
// location, so a register position refuses it outright, and a write mask or
// zeroing decoration belongs to a destination alone, which its encoder lifts
// before the position checks see the operand: any spelling that survives to
// here sits on a position that takes none.
func (in ExtInstr) amd64PlainReg(op ExtOperand, max, pos int, probe bool) error {
	if op.Broadcast {
		if probe {
			return errRowDeclined
		}
		return errorf("%s: operand %d carries a broadcast, the position takes a register", in.Name, pos)
	}
	if op.HasMask {
		if probe {
			return errRowDeclined
		}
		return errorf("%s: operand %d carries a write mask, the position takes none", in.Name, pos)
	}
	if op.Zeroing {
		if probe {
			return errRowDeclined
		}
		return errorf("%s: operand %d carries zeroing, the position takes none", in.Name, pos)
	}
	if op.Round != ExtRoundNone {
		if probe {
			return errRowDeclined
		}
		return errorf("%s: operand %d carries a rounding control, the position takes none", in.Name, pos)
	}
	if op.Arr != ExtArrNone {
		if probe {
			return errRowDeclined
		}
		return errorf("%s: operand %d carries an arrangement suffix, the amd64 layer takes none", in.Name, pos)
	}
	if op.Qual != ExtQualNone {
		if probe {
			return errRowDeclined
		}
		return errorf("%s: operand %d carries a predicate qualifier, the amd64 layer takes none", in.Name, pos)
	}
	if op.Reg < 0 || op.Reg > max {
		if probe {
			return errRowDeclined
		}
		return errorf("%s: operand %d is register %d, outside 0-%d", in.Name, pos, op.Reg, max)
	}
	return nil
}

// amd64Vector checks one vector operand against the class the entry encodes.
// The broadcast spelling is named before the kind, so the diagnostic says
// what the operand carries rather than what the position wanted.
func (in ExtInstr) amd64Vector(op ExtOperand, class ExtOperandKind, pos int, probe bool) error {
	if op.Broadcast {
		if probe {
			return errRowDeclined
		}
		return errorf("%s: operand %d carries a broadcast, the position takes a register", in.Name, pos)
	}
	if op.Kind != class {
		article := "a"
		if class == ExtXMM {
			article = "an"
		}
		if probe {
			return errRowDeclined
		}
		return errorf("%s: operand %d wants %s %s, got %s", in.Name, pos, article, class, op.Kind)
	}
	return in.amd64PlainReg(op, 31, pos, probe)
}

// amd64VexVector checks one vector operand against the class a VEX entry
// encodes: the register runs 0..15, VEX carrying four register bits where
// EVEX carries five.
func (in ExtInstr) amd64VexVector(op ExtOperand, class ExtOperandKind, pos int, probe bool) error {
	if op.Broadcast {
		if probe {
			return errRowDeclined
		}
		return errorf("%s: operand %d carries a broadcast, the position takes a register", in.Name, pos)
	}
	if op.Kind != class {
		article := "a"
		if class == ExtXMM {
			article = "an"
		}
		if probe {
			return errRowDeclined
		}
		return errorf("%s: operand %d wants %s %s, got %s", in.Name, pos, article, class, op.Kind)
	}
	return in.amd64PlainReg(op, 15, pos, probe)
}

// amd64Gpr checks the general-register operand against the width the entry
// encodes: the W bit picks 32-bit or 64-bit, unless the entry ignores W, and
// the general registers run 0..15.
func (in ExtInstr) amd64Gpr(op ExtOperand, pos int, probe bool) error {
	want := ExtR32
	if in.Bytes[2]&0x80 != 0 {
		want = ExtR64
	}
	if in.Wig {
		if op.Kind != ExtR32 && op.Kind != ExtR64 {
			if probe {
				return errRowDeclined
			}
			return errorf("%s: operand %d wants a 32-bit or 64-bit general register, got %s", in.Name, pos, op.Kind)
		}
	} else if op.Kind != want {
		if probe {
			return errRowDeclined
		}
		return errorf("%s: operand %d wants a %s, got %s", in.Name, pos, want, op.Kind)
	}
	return in.amd64PlainReg(op, 15, pos, probe)
}

// encodeAmd64 encodes one amd64 row for its callers.  It keeps the full
// refusal sentences the surface reports: the probe context reaches the tree
// through encodeAmd64Probed alone.
func (in ExtInstr) encodeAmd64(ops []ExtOperand) ([]byte, error) {
	return in.encodeAmd64Probed(ops, false)
}

// encodeAmd64Probed is the encode tree's dispatcher with the context the
// callers read off the shared Encode cannot carry.  The probe flag names the
// ambiguity probe's context: the walk over a mnemonic's rows asks only
// whether a row takes the operands, so a decline hands back errRowDeclined
// and an accept lays no result bytes, answering (nil, nil).  The verdict the
// probe walks on, the error's absence, is exactly what Encode answers with a
// refusal; the sentences reaching a user stay the words errorf defers and
// refusal renders.
func (in ExtInstr) encodeAmd64Probed(ops []ExtOperand, probe bool) ([]byte, error) {
	// The flag suppression belongs to the APX scalar forms alone: a word of
	// any other shape that meets the decoration refuses it rather than
	// encoding it away, so a .NF spelled on a vector or legacy row answers
	// the statement's own name instead of laying the undecorated word.
	if !in.Form.AmdApx() {
		for i, op := range ops {
			if op.NoFlags {
				if probe {
					return nil, errRowDeclined
				}
				return nil, errorf("%s: operand %d carries the .NF suppression, the form takes none", in.Name, i+1)
			}
		}
	}
	switch in.Form {
	case ExtFormAmdVec3:
		if in.Vex {
			return in.encodeAmdVexVec3(ops, probe)
		}
		return in.encodeAmdVec3(ops, probe)
	case ExtFormAmdVec3Half:
		return in.encodeAmdVec3Half(ops, probe)
	case ExtFormAmdVec2, ExtFormAmdVec2Half, ExtFormAmdVec2Wide, ExtFormAmdVec2Quarter,
		ExtFormAmdVec2ToQuarter:
		if in.Vex {
			return in.encodeAmdVexVec2(ops, probe)
		}
		return in.encodeAmdVec2(ops, probe)
	case ExtFormAmdMask2:
		return in.encodeAmdMask2(ops, probe)
	case ExtFormAmdVecGprVec:
		return in.encodeAmdVecGprVec(ops, probe)
	case ExtFormAmdGprVec, ExtFormAmdVecGpr:
		return in.encodeAmdGprPair(ops, probe)
	case ExtFormAmdMemVec:
		if in.Vex {
			return in.encodeAmdVexMemVec(ops, probe)
		}
		return in.encodeAmdMemVec(ops, probe)
	case ExtFormAmdVecMem:
		return in.encodeAmdVecMem(ops, probe)
	case ExtFormAmdVec3Imm:
		if in.Vex {
			return in.encodeAmdVexVec3Imm(ops, probe)
		}
		return in.encodeAmdVec3Imm(ops, probe)
	case ExtFormAmdMask2Imm:
		return in.encodeAmdMask2Imm(ops, probe)
	case ExtFormAmdMask1Imm:
		return in.encodeAmdMask1Imm(ops, probe)
	case ExtFormAmdVec2Imm:
		return in.encodeAmdVec2Imm(ops, probe)
	case ExtFormAmdGprMem:
		return in.encodeAmdGprMem(ops, probe)
	case ExtFormAmdEvexGprMem:
		return in.encodeAmdEvexGprMem(ops, probe)
	case ExtFormAmdApxSrcRm:
		return in.encodeAmdApxSrcRm(ops, probe)
	case ExtFormAmdApxRmDest:
		return in.encodeAmdApxRmDest(ops, probe)
	case ExtFormAmdApxImmRm:
		return in.encodeAmdApxImmRm(ops, probe)
	case ExtFormAmdApxRm:
		return in.encodeAmdApxRm(ops, probe)
	case ExtFormAmdApxVvvvDest:
		return in.encodeAmdApxVvvvDest(ops, probe)
	case ExtFormAmdApxNddSrcRm:
		return in.encodeAmdApxNddSrcRm(ops, probe)
	case ExtFormAmdApxNddRmSrc:
		return in.encodeAmdApxNddRmSrc(ops, probe)
	case ExtFormAmdApxNddImmRm:
		return in.encodeAmdApxNddImmRm(ops, probe)
	case ExtFormAmdApxNddRm:
		return in.encodeAmdApxNddRm(ops, probe)
	case ExtFormAmdApxNddCount:
		return in.encodeAmdApxNddCount(ops, probe)
	case ExtFormAmdMemGpr:
		return in.encodeAmdMemGpr(ops, probe)
	case ExtFormAmdGpr2Mem:
		return in.encodeAmdGpr2Mem(ops, probe)
	case ExtFormAmdNone:
		return in.encodeAmdNone(ops, probe)
	case ExtFormAmdRm16:
		return in.encodeAmdRm16(ops, probe)
	case ExtFormAmdRm64:
		return in.encodeAmdRm64(ops, probe)
	case ExtFormAmdMem8:
		return in.encodeAmdMem8(ops, probe)
	default:
		if probe {
			return nil, errRowDeclined
		}
		return nil, errorf("%s: unknown form %d", in.Name, in.Form)
	}
}

// Amd64ExtRowAccepts reports whether one amd64 registry row takes the
// operands, the ambiguity probe's verdict on a single row: the answer is
// exactly what Encode gives with the absence of its error, because both
// walk the same tree and the probe context only replaces each refusal with
// the shared sentinel and lays no result bytes on the accept.  The point is
// the walks that test a mnemonic's rows one after another: the walk of the
// resolution asks every row this question, and only the row that answers
// yes is encoded for real, so the declines of the walk build no sentence.
// A refusal naming the decline is text a caller reads at the surface, never
// one per row the caller only tests.  A row of another architecture or an
// operand count the form does not take answers false, the same verdict the
// row's Encode gives with its error.
func Amd64ExtRowAccepts(in ExtInstr, ops []ExtOperand) bool {
	if len(ops) != in.Form.Arity() {
		return false
	}
	_, err := in.encodeAmd64Probed(ops, true)
	return err == nil
}

// encodeAmdNone lays the zero-operand system word: the template is the
// instruction whole, a fixed byte sequence whose ModR/M the mnemonic names,
// so nothing is filled in and a copy of the bytes is the encoding.  A REX
// prefix extends nothing on these words and a legacy one belongs to no
// spelling, which the operand-free form makes unrepresentable.
func (in ExtInstr) encodeAmdNone(ops []ExtOperand, probe bool) ([]byte, error) {
	if probe {
		return nil, nil
	}
	return append([]byte(nil), in.Bytes...), nil
}

// encodeAmdRm16 fills the legacy r/m16 form: one 16-bit register or m16
// memory operand in the ModR/M r/m field, LKGS AX and LKGS 4660(RCX) shape.
// The 32-bit and 64-bit spellings of the same register refuse, the word
// reading exactly sixteen bits whichever way its operand size would go.
func (in ExtInstr) encodeAmdRm16(ops []ExtOperand, probe bool) ([]byte, error) {
	switch ops[0].Kind {
	case ExtR16:
		if err := in.amd64PlainReg(ops[0], 15, 1, probe); err != nil {
			return nil, err
		}
		if probe {
			return nil, nil
		}
		return amd64EncodeLegacyRm(in.Bytes, ops[0].Reg), nil
	case ExtMem:
		return in.amd64LegacyRmMemBytes(in.Bytes, ops[0], 1, probe)
	default:
		if probe {
			return nil, errRowDeclined
		}
		return nil, errorf("%s: operand 1 wants a 16-bit general register or a memory operand, got %s", in.Name, ops[0].Kind)
	}
}

// encodeAmdRm64 fills the legacy form whose one 64-bit register rides the
// ModR/M r/m field: SENDUIPI RCX shape, register alone.  The 32-bit and
// 16-bit spellings refuse, exactly the split the GNU assembler draws on the
// family (senduipi %rcx accepted, senduipi %ecx refused with "operand size
// mismatch", measured 2026-10-18 on as 2.46.1), and the memory form refuses
// the same way ("operand type mismatch", measured the same day).  The CET
// shadow-stack pointer moves ride the form too, their templates carrying
// the leading REX slot the word demands: incsspq and rdsspq, register
// alone with the memory form refused "operand type mismatch" (measured
// 2026-10-28 on as 2.46.1).
func (in ExtInstr) encodeAmdRm64(ops []ExtOperand, probe bool) ([]byte, error) {
	if ops[0].Kind != ExtR64 {
		if probe {
			return nil, errRowDeclined
		}
		return nil, errorf("%s: operand 1 wants a 64-bit general register, got %s", in.Name, ops[0].Kind)
	}
	if err := in.amd64PlainReg(ops[0], 15, 1, probe); err != nil {
		return nil, err
	}
	if probe {
		return nil, nil
	}
	return amd64EncodeLegacyRm(in.Bytes, ops[0].Reg), nil
}

// encodeAmdMem8 fills the legacy m8 form: one memory operand alone in the
// ModR/M r/m field, PREFETCHIT0 (RCX) shape, the register form the same
// opcode's hint NOP spells and the entry refuses ("operand type mismatch
// for `prefetchit0'", measured 2026-10-18 on as 2.46.1).  The displacement
// choices stay the classic ones no legacy word scales.  The memory width
// the word reads is the row's own metadata, never a bit of the shape: the
// CET busy-bit pair RSTORSSP and CLRSSBSY rides the same memory-only slash
// spelling over an F3-prefixed four-byte template, reading the m64 the
// manual names (the register form refused "operand type mismatch",
// measured 2026-10-28 on as 2.46.1).
func (in ExtInstr) encodeAmdMem8(ops []ExtOperand, probe bool) ([]byte, error) {
	if ops[0].Kind != ExtMem {
		if probe {
			return nil, errRowDeclined
		}
		return nil, errorf("%s: operand 1 wants a memory operand, got %s", in.Name, ops[0].Kind)
	}
	return in.amd64LegacyRmMemBytes(in.Bytes, ops[0], 1, probe)
}

// amd64LegacyPrefixLen counts the mandatory legacy prefix bytes a template
// carries ahead of its two-byte opcode: F2 and F3 count, the 0F escape
// itself does not.
func amd64LegacyPrefixLen(b []byte) int {
	n := 0
	for n < len(b) && (b[n] == 0xF2 || b[n] == 0xF3) {
		n++
	}
	return n
}

// amd64EncodeLegacyRm returns the legacy template with its register operand
// filled into the ModR/M r/m field: mod 11 spells the register, REX.B
// extends it into 8-15, laid after the mandatory prefix and ahead of the 0F
// escape, and the template's fixed reg field rides the ModR/M unchanged.
// A template opening with a bare REX slot (the 00 or 08 the legacy store
// rows carry, never a prefix byte) states the width the word demands: the
// slot rides the REX byte beside the r/m extension, so the INCSSPQ row
// lays the REX.W the manual's "REX.W + F3 0F AE /5" spells even for the
// low eight registers (the words GNU as 2.46.1 lays down, measured
// 2026-10-28: incsspq %rax = f3 48 0f ae e8, no REX on the W0 spelling
// where a row carries one).
func amd64EncodeLegacyRm(b []byte, rm int) []byte {
	w, head := byte(0), b
	if amd64LegacyPrefixLen(b) == 0 && len(b) > 4 && (b[0] == 0x00 || b[0] == 0x08) {
		w, head = b[0], b[1:]
	}
	n := amd64LegacyPrefixLen(head)
	out := make([]byte, 0, len(head)+2)
	out = append(out, head[:n]...)
	if rex := w | byte((rm&8)>>3); rex != 0 {
		out = append(out, 0x40|rex)
	}
	out = append(out, head[n:len(head)-1]...)
	return append(out, 0xC0|head[len(head)-1]&0x38|byte(rm&7))
}

// amd64EncodeLegacyMem returns the legacy template with the base-relative
// memory operand filled in: the base rides the ModR/M r/m field, REX.B
// extends it into 8-15, the mod bits and displacement bytes follow the
// classic choices amd64DispTail makes over the plain disp8 and disp32 a
// legacy word carries, and RSP and R12 demand their SIB byte.  The
// template's fixed reg field rides the ModR/M unchanged.
func amd64EncodeLegacyMem(b []byte, base int, disp int64) []byte {
	n := amd64LegacyPrefixLen(b)
	out := make([]byte, 0, len(b)+6)
	out = append(out, b[:n]...)
	if base&8 != 0 {
		out = append(out, 0x41)
	}
	rm := base & 7
	mod, val, dn := amd64DispTail(disp, rm == 5)
	out = append(out, b[n:len(b)-1]...)
	out = append(out, mod<<6|b[len(b)-1]&0x38|byte(rm))
	if rm == 4 {
		// RSP and R12 need the SIB byte: no index, base 100.
		out = append(out, 0x24)
	}
	return amd64AppendDisp(out, val, dn)
}

// amd64EncodeLegacyScaledMem returns the legacy template with a
// base-plus-scaled-index memory operand filled in: the SIB byte follows the
// ModR/M and carries the scale field, the index and the base, whose number
// rides the r/m field as 100, with REX.X extending the index and REX.B the
// base into 8-15.  The displacement choices stay the classic ones, with the
// RBP and R13 bases keeping their forced displacement.
func amd64EncodeLegacyScaledMem(b []byte, base, index, scale int, disp int64) []byte {
	n := amd64LegacyPrefixLen(b)
	out := make([]byte, 0, len(b)+7)
	out = append(out, b[:n]...)
	rex := byte(0)
	if index&8 != 0 {
		rex = 0x42
	}
	if base&8 != 0 {
		rex |= 0x41
	}
	if rex != 0 {
		out = append(out, rex)
	}
	rm := base & 7
	mod, val, dn := amd64DispTail(disp, rm == 5)
	out = append(out, b[n:len(b)-1]...)
	out = append(out, mod<<6|b[len(b)-1]&0x38|4)
	out = append(out, amd64Sib(rm, index, scale))
	return amd64AppendDisp(out, val, dn)
}

// amd64EncodeLegacyRmRip returns the legacy template with the RIP-relative
// memory operand filled in: mod 00, r/m 101, no SIB byte and the displacement
// as disp32, the template's fixed reg field riding the ModR/M unchanged.
func amd64EncodeLegacyRmRip(b []byte, disp int64) []byte {
	n := amd64LegacyPrefixLen(b)
	out := make([]byte, 0, len(b)+4)
	out = append(out, b[:n]...)
	out = append(out, b[n:len(b)-1]...)
	out = append(out, b[len(b)-1]&0x38|5)
	return append(out, byte(disp), byte(disp>>8), byte(disp>>16), byte(disp>>24))
}

// amd64EncodeLegacyRmBaseless returns the legacy template with a baseless
// memory operand filled in: the absolute address and the index-only form,
// whose ModR/M is mod 00, r/m 100 and whose SIB byte carries the optional
// scaled index over base field 101, forcing the displacement to disp32;
// REX.X extends the index into 8-15.
func amd64EncodeLegacyRmBaseless(b []byte, index, scale int, disp int64) []byte {
	n := amd64LegacyPrefixLen(b)
	out := make([]byte, 0, len(b)+6)
	out = append(out, b[:n]...)
	sib := byte(0x25)
	if index >= 0 {
		if index&8 != 0 {
			out = append(out, 0x42)
		}
		sib = amd64Sib(5, index, scale)
	}
	out = append(out, b[n:len(b)-1]...)
	out = append(out, b[len(b)-1]&0x38|4)
	return append(out, sib, byte(disp), byte(disp>>8), byte(disp>>16), byte(disp>>24))
}

// amd64LegacyRmMemBytes encodes one validated memory position of a legacy
// template: the plain base-plus-displacement form, the scaled index over it,
// the RIP-relative form and the baseless absolute and index-only forms, over
// the classic displacement choices no legacy word scales.  The operand must
// have passed amd64Memory's kind gate, which the encode paths reach at the
// entry's one memory position.
func (in ExtInstr) amd64LegacyRmMemBytes(b []byte, op ExtOperand, pos int, probe bool) ([]byte, error) {
	base, disp, err := in.amd64MemorySpan(op, pos, 15, probe)
	if err != nil {
		return nil, err
	}
	if base == ExtRipBase {
		if probe {
			return nil, nil
		}
		return amd64EncodeLegacyRmRip(b, disp), nil
	}
	if base == ExtBaseless {
		index, scale := -1, 1
		if op.HasIndex {
			index, scale, err = in.amd64IndexSpan(op, pos, 15, probe)
			if err != nil {
				return nil, err
			}
		}
		if probe {
			return nil, nil
		}
		return amd64EncodeLegacyRmBaseless(b, index, scale, disp), nil
	}
	if op.HasIndex {
		index, scale, err := in.amd64IndexSpan(op, pos, 15, probe)
		if err != nil {
			return nil, err
		}
		if probe {
			return nil, nil
		}
		return amd64EncodeLegacyScaledMem(b, base, index, scale, disp), nil
	}
	if probe {
		return nil, nil
	}
	return amd64EncodeLegacyMem(b, base, disp), nil
}

// encodeAmdVec3 fills the non-destructive three-vector form: src1, src2,
// dest, all under one register class.  An entry with Mem set takes the
// memory shape of that position too: the second source of the scalar
// arithmetic, spelled xmm3/m16 in the manual, may be a base-relative
// operand, which rides the r/m field with its displacement bytes after the
// opcode, and the packed entries lay the source's broadcast factor over the
// same encoding as EVEX.b.  An entry with Er or Sae set takes the rounding
// decoration on its register form alone: the memory shape refuses one, the
// embedded rounding and the broadcast share EVEX.b and cannot ride the same
// word.
func (in ExtInstr) encodeAmdVec3(ops []ExtOperand, probe bool) ([]byte, error) {
	class := amd64LengthClass(in.Bytes)
	if err := in.amd64Vector(ops[0], class, 1, probe); err != nil {
		return nil, err
	}
	if in.Mem == 2 && ops[1].Kind == ExtMem {
		dest, mask, zeroing, round, err := in.amd64WriteMask(ops[2], 3, probe)
		if err != nil {
			return nil, err
		}
		if round != ExtRoundNone {
			if probe {
				return nil, errRowDeclined
			}
			return nil, errorf("%s: the memory form takes no rounding control, the decoration belongs to the register form", in.Name)
		}
		if err := in.amd64Vector(dest, class, 3, probe); err != nil {
			return nil, err
		}
		out, err := in.amd64MemBytes(in.Bytes, dest.Reg, ops[0].Reg, ops[1], 2, probe)
		if err != nil {
			return nil, err
		}
		if probe {
			return nil, nil
		}
		amd64ApplyMask(out, mask, zeroing)
		return out, nil
	}
	for i, op := range ops[1:2] {
		if err := in.amd64Vector(op, class, i+2, probe); err != nil {
			return nil, err
		}
	}
	dest, mask, zeroing, round, err := in.amd64WriteMask(ops[2], 3, probe)
	if err != nil {
		return nil, err
	}
	if err := in.amd64Vector(dest, class, 3, probe); err != nil {
		return nil, err
	}
	if probe {
		return nil, nil
	}
	out := amd64Encode(in.Bytes, dest.Reg, ops[0].Reg, ops[1].Reg)
	amd64ApplyMask(out, mask, zeroing)
	amd64ApplyRounding(out, round)
	return out, nil
}

// encodeAmdVec3Half fills the non-destructive three-vector form whose
// destination is the half-width companion of the two sources: src1, src2,
// dest, where L'L names the sources and the destination narrows, equal at
// 128 bits.  VCVTBIASPH2BF8 Y6, Z5, Z4 shape, the manual's xmm1, zmm2,
// zmm3/m512 lines.  An entry with Mem set takes the memory shape of the
// second source, full-width, and the destination takes the the explicit K write
// mask the entry declares.
func (in ExtInstr) encodeAmdVec3Half(ops []ExtOperand, probe bool) ([]byte, error) {
	class := amd64LengthClass(in.Bytes)
	destClass := amd64HalfClass(class)
	if err := in.amd64Vector(ops[0], class, 1, probe); err != nil {
		return nil, err
	}
	if in.Mem == 2 && ops[1].Kind == ExtMem {
		dest, mask, zeroing, round, err := in.amd64WriteMask(ops[2], 3, probe)
		if err != nil {
			return nil, err
		}
		if round != ExtRoundNone {
			if probe {
				return nil, errRowDeclined
			}
			return nil, errorf("%s: the memory form takes no rounding control, the decoration belongs to the register form", in.Name)
		}
		if err := in.amd64Vector(dest, destClass, 3, probe); err != nil {
			return nil, err
		}
		out, err := in.amd64MemBytes(in.Bytes, dest.Reg, ops[0].Reg, ops[1], 2, probe)
		if err != nil {
			return nil, err
		}
		if probe {
			return nil, nil
		}
		amd64ApplyMask(out, mask, zeroing)
		return out, nil
	}
	if err := in.amd64Vector(ops[1], class, 2, probe); err != nil {
		return nil, err
	}
	dest, mask, zeroing, round, err := in.amd64WriteMask(ops[2], 3, probe)
	if err != nil {
		return nil, err
	}
	if err := in.amd64Vector(dest, destClass, 3, probe); err != nil {
		return nil, err
	}
	if probe {
		return nil, nil
	}
	out := amd64Encode(in.Bytes, dest.Reg, ops[0].Reg, ops[1].Reg)
	amd64ApplyMask(out, mask, zeroing)
	amd64ApplyRounding(out, round)
	return out, nil
}

// encodeAmdVexVec3 fills the VEX-encoded three-vector form: src1, src2,
// dest, the layout the AVX extensions carry over the two-byte VEX prefix.
// An entry with Mem set takes the memory shape of the second source, the
// base-relative and scaled-index spellings amd64MemBytes lays over the EVEX
// words and the classic displacement choices amd64EncodeVexMemory keeps.
// The registers run 0..15 and the decorations are refused: a VEX row
// carries no mask, broadcast or rounding capability, which the same
// validators that gate the EVEX entries enforce here, so a decorated
// operand is an error and never a silently dropped spelling.
func (in ExtInstr) encodeAmdVexVec3(ops []ExtOperand, probe bool) ([]byte, error) {
	class := amd64VexLengthClass(in.Bytes)
	if err := in.amd64VexVector(ops[0], class, 1, probe); err != nil {
		return nil, err
	}
	if in.Mem == 2 && ops[1].Kind == ExtMem {
		dest, mask, zeroing, round, err := in.amd64WriteMask(ops[2], 3, probe)
		if err != nil {
			return nil, err
		}
		if round != ExtRoundNone {
			if probe {
				return nil, errRowDeclined
			}
			return nil, errorf("%s: the memory form takes no rounding control, the decoration belongs to the register form", in.Name)
		}
		if err := in.amd64VexVector(dest, class, 3, probe); err != nil {
			return nil, err
		}
		out, err := in.amd64VexMemBytes(in.Bytes, dest.Reg, ops[0].Reg, ops[1], 2, probe)
		if err != nil {
			return nil, err
		}
		if probe {
			return nil, nil
		}
		amd64ApplyMask(out, mask, zeroing)
		return out, nil
	}
	for i, op := range ops[1:2] {
		if err := in.amd64VexVector(op, class, i+2, probe); err != nil {
			return nil, err
		}
	}
	dest, mask, zeroing, round, err := in.amd64WriteMask(ops[2], 3, probe)
	if err != nil {
		return nil, err
	}
	if err := in.amd64VexVector(dest, class, 3, probe); err != nil {
		return nil, err
	}
	if probe {
		return nil, nil
	}
	out := amd64EncodeVex(in.Bytes, dest.Reg, ops[0].Reg, ops[1].Reg)
	amd64ApplyMask(out, mask, zeroing)
	amd64ApplyRounding(out, round)
	return out, nil
}

// encodeAmdMemVec fills the memory-load form: mem, dest.  VMOVSH X30,
// 4660(R8) shape, the manual's xmm1the explicit K operand with the .Z tail, m16 lines beside the register
// form.  The form reads one value from memory, so the third register slot
// stays unused, which the encoding spells as vvvv 1111; an entry that
// carries Mask takes the write mask and zeroing on the destination the
// register form takes them on.
func (in ExtInstr) encodeAmdMemVec(ops []ExtOperand, probe bool) ([]byte, error) {
	class := amd64LengthClass(in.Bytes)
	dest, mask, zeroing, round, err := in.amd64WriteMask(ops[1], 2, probe)
	if err != nil {
		return nil, err
	}
	if round != ExtRoundNone {
		if probe {
			return nil, errRowDeclined
		}
		return nil, errorf("%s: the memory form takes no rounding control, the decoration belongs to the register form", in.Name)
	}
	if err := in.amd64Vector(dest, class, 2, probe); err != nil {
		return nil, err
	}
	out, err := in.amd64MemBytes(in.Bytes, dest.Reg, -1, ops[0], 1, probe)
	if err != nil {
		return nil, err
	}
	if probe {
		return nil, nil
	}
	amd64ApplyMask(out, mask, zeroing)
	return out, nil
}

// encodeAmdVexMemVec fills the VEX-encoded memory-load form: mem, dest, the
// mirror encodeAmdMemVec is over the two-byte escape.  The form reads one
// value from memory, so the third register slot stays unused, and a VEX row
// carries no mask and no rounding, which the validators refuse before the
// encoding, so a decorated operand is an error and never a silently dropped
// spelling.
func (in ExtInstr) encodeAmdVexMemVec(ops []ExtOperand, probe bool) ([]byte, error) {
	class := amd64VexLengthClass(in.Bytes)
	dest, mask, zeroing, round, err := in.amd64WriteMask(ops[1], 2, probe)
	if err != nil {
		return nil, err
	}
	if round != ExtRoundNone {
		if probe {
			return nil, errRowDeclined
		}
		return nil, errorf("%s: the memory form takes no rounding control, the decoration belongs to the register form", in.Name)
	}
	if err := in.amd64VexVector(dest, class, 2, probe); err != nil {
		return nil, err
	}
	out, err := in.amd64VexMemBytes(in.Bytes, dest.Reg, -1, ops[0], 1, probe)
	if err != nil {
		return nil, err
	}
	if probe {
		return nil, nil
	}
	amd64ApplyMask(out, mask, zeroing)
	return out, nil
}

// encodeAmdVexVec2 fills the VEX-encoded two-vector form: src, dest, the
// mirror encodeAmdVec2 is over the two-byte escape, whose half form narrows
// the destination the same way.  The registers run 0..15 and the
// decorations are refused, the validators that gate every VEX row; the
// memory shape of the source keeps the classic displacement choices
// amd64VexMemBytes lays.
func (in ExtInstr) encodeAmdVexVec2(ops []ExtOperand, probe bool) ([]byte, error) {
	class := amd64VexLengthClass(in.Bytes)
	destClass, srcClass := class, class
	switch in.Form {
	case ExtFormAmdVec2Half:
		destClass = amd64HalfClass(class)
	case ExtFormAmdVec2Wide:
		srcClass = amd64HalfClass(class)
	case ExtFormAmdVec2Quarter:
		srcClass = ExtXMM
	case ExtFormAmdVec2ToQuarter:
		destClass = ExtXMM
	}
	dest, mask, zeroing, round, err := in.amd64WriteMask(ops[1], 2, probe)
	if err != nil {
		return nil, err
	}
	if in.Mem == 1 && ops[0].Kind == ExtMem {
		// The memory spelling is validated before the destination, the
		// order the EVEX twin keeps.
		if _, _, err := in.amd64MemorySpan(ops[0], 1, 15, probe); err != nil {
			return nil, err
		}
		if round != ExtRoundNone {
			if probe {
				return nil, errRowDeclined
			}
			return nil, errorf("%s: the memory form takes no rounding control, the decoration belongs to the register form", in.Name)
		}
		if err := in.amd64VexVector(dest, destClass, 2, probe); err != nil {
			return nil, err
		}
		out, err := in.amd64VexMemBytes(in.Bytes, dest.Reg, -1, ops[0], 1, probe)
		if err != nil {
			return nil, err
		}
		if probe {
			return nil, nil
		}
		amd64ApplyMask(out, mask, zeroing)
		return out, nil
	}
	if err := in.amd64VexVector(ops[0], srcClass, 1, probe); err != nil {
		return nil, err
	}
	if err := in.amd64VexVector(dest, destClass, 2, probe); err != nil {
		return nil, err
	}
	if probe {
		return nil, nil
	}
	out := amd64EncodeVex(in.Bytes, dest.Reg, -1, ops[0].Reg)
	amd64ApplyMask(out, mask, zeroing)
	amd64ApplyRounding(out, round)
	return out, nil
}

// encodeAmdVecMem fills the memory-store form: src, mem.  VMOVSH 4660(R9),
// X29 shape, the manual's m16, xmm1 lines.  The register source sits in the
// ModR/M reg field and the memory destination in r/m, and vvvv stays
// unused.
func (in ExtInstr) encodeAmdVecMem(ops []ExtOperand, probe bool) ([]byte, error) {
	class := amd64LengthClass(in.Bytes)
	if err := in.amd64Vector(ops[0], class, 1, probe); err != nil {
		return nil, err
	}
	return in.amd64MemBytes(in.Bytes, ops[0].Reg, -1, ops[1], 2, probe)
}

// encodeAmdVec2 fills the two-vector form: src, dest.  The half form narrows
// the destination: VCVTNEPS2BF16 converts 512 bits of source into 256 bits
// of destination, and at 128 bits the companion stays the class itself.  The
// wide form narrows the source instead, the widening FP16 conversions, where
// L'L names the destination: VCVTPH2DQ converts 256 bits of source into 512
// bits of destination.  The two quarter forms hold one operand in the XMM
// class at every length: the source under the widening VCVTPH2QQ, the
// destination under the narrowing VCVTQQ2PH.  An entry with Mem set takes
// the memory shape of the source position too: the compares and the packed
// square root read their source from memory, the packed square root's source
// carrying the broadcast factor as EVEX.b, and the narrow BF16 convert reads
// its full-width source there.  An entry with Er or Sae set takes the
// rounding decoration on its register form alone; the memory shape refuses
// one.
func (in ExtInstr) encodeAmdVec2(ops []ExtOperand, probe bool) ([]byte, error) {
	class := amd64LengthClass(in.Bytes)
	destClass, srcClass := class, class
	switch in.Form {
	case ExtFormAmdVec2Half:
		destClass = amd64HalfClass(class)
	case ExtFormAmdVec2Wide:
		srcClass = amd64HalfClass(class)
	case ExtFormAmdVec2Quarter:
		srcClass = ExtXMM
	case ExtFormAmdVec2ToQuarter:
		destClass = ExtXMM
	}
	dest, mask, zeroing, round, err := in.amd64WriteMask(ops[1], 2, probe)
	if err != nil {
		return nil, err
	}
	if in.Mem == 1 && ops[0].Kind == ExtMem {
		// The memory spelling is validated before the destination: on the
		// narrow form the destination's narrowed class is the likelier
		// rejection, but a miswritten source spelling names itself first.
		if _, _, err := in.amd64MemorySpan(ops[0], 1, 15, probe); err != nil {
			return nil, err
		}
		if round != ExtRoundNone {
			if probe {
				return nil, errRowDeclined
			}
			return nil, errorf("%s: the memory form takes no rounding control, the decoration belongs to the register form", in.Name)
		}
		if err := in.amd64Vector(dest, destClass, 2, probe); err != nil {
			return nil, err
		}
		out, err := in.amd64MemBytes(in.Bytes, dest.Reg, -1, ops[0], 1, probe)
		if err != nil {
			return nil, err
		}
		if probe {
			return nil, nil
		}
		amd64ApplyMask(out, mask, zeroing)
		return out, nil
	}
	if err := in.amd64Vector(ops[0], srcClass, 1, probe); err != nil {
		return nil, err
	}
	if err := in.amd64Vector(dest, destClass, 2, probe); err != nil {
		return nil, err
	}
	if probe {
		return nil, nil
	}
	out := amd64Encode(in.Bytes, dest.Reg, -1, ops[0].Reg)
	amd64ApplyMask(out, mask, zeroing)
	amd64ApplyRounding(out, round)
	return out, nil
}

// encodeAmdMask2 fills the mask-destination form: src1, src2, dest, where the
// destination is an opmask register and both sources share the class.  An
// entry with Mem set takes the memory shape of the second source, the manual's
// zmm3/m512 and its broadcast factor: the indices compare straight out of
// memory, the opmask destination riding the ModR/M reg field beside them.
func (in ExtInstr) encodeAmdMask2(ops []ExtOperand, probe bool) ([]byte, error) {
	class := amd64LengthClass(in.Bytes)
	if err := in.amd64Vector(ops[0], class, 1, probe); err != nil {
		return nil, err
	}
	if ops[2].Kind != ExtKReg {
		if probe {
			return nil, errRowDeclined
		}
		return nil, errorf("%s: operand 3 wants an opmask register, got %s", in.Name, ops[2].Kind)
	}
	if err := in.amd64PlainReg(ops[2], 7, 3, probe); err != nil {
		return nil, err
	}
	if in.Mem == 2 && ops[1].Kind == ExtMem {
		return in.amd64MemBytes(in.Bytes, ops[2].Reg, ops[0].Reg, ops[1], 2, probe)
	}
	if err := in.amd64Vector(ops[1], class, 2, probe); err != nil {
		return nil, err
	}
	if probe {
		return nil, nil
	}
	return amd64Encode(in.Bytes, ops[2].Reg, ops[0].Reg, ops[1].Reg), nil
}

// amd64Imm8 validates the leading immediate operand of an imm8-control form:
// an ExtImm with no shift, inside the unsigned byte range, and free of the
// bits the entry's control layout reserves.  The reserved upper nibble of
// the VGETMANTSH control must encode as zero.  The compare predicate layout
// carries no span narrower than the byte: the SDM dispatches every compare
// family on CASE (imm8 & 0x1F), so bits 7:5 ride the word unrefused, and
// the oracles answer the same: GNU as 2.46.1 accepts all 256 values on
// VCMPPH, VCMPBF16 and VCMPSH alike, refusing only outside the byte
// ("operand type mismatch", swept 2026-10-21), and go tool asm 1.27.3 the
// same on the VCMPPD, VCMPPS, VCMPSD and VCMPSS names it knows.
func (in ExtInstr) amd64Imm8(op ExtOperand, pos int, probe bool) (byte, error) {
	if op.Kind != ExtImm {
		if probe {
			return 0, errRowDeclined
		}
		return 0, errorf("%s: operand %d wants an immediate control byte, got %s", in.Name, pos, op.Kind)
	}
	if op.Arr != ExtArrNone {
		if probe {
			return 0, errRowDeclined
		}
		return 0, errorf("%s: operand %d carries an arrangement suffix, the amd64 layer takes none", in.Name, pos)
	}
	if op.HasShift {
		if probe {
			return 0, errRowDeclined
		}
		return 0, errorf("%s: operand %d carries a shift, the amd64 imm8 forms take none", in.Name, pos)
	}
	if op.HasMask {
		if probe {
			return 0, errRowDeclined
		}
		return 0, errorf("%s: operand %d carries a write mask, the immediate takes none", in.Name, pos)
	}
	if op.Zeroing {
		if probe {
			return 0, errRowDeclined
		}
		return 0, errorf("%s: operand %d carries zeroing, the immediate takes none", in.Name, pos)
	}
	if op.Round != ExtRoundNone {
		if probe {
			return 0, errRowDeclined
		}
		return 0, errorf("%s: operand %d carries a rounding control, the immediate takes none", in.Name, pos)
	}
	if op.Imm < 0 || op.Imm > 255 {
		if probe {
			return 0, errRowDeclined
		}
		return 0, errorf("%s: operand %d is immediate %d, outside the unsigned byte range 0-255", in.Name, pos, op.Imm)
	}
	if in.Imm8 == ExtImm8GetMant && op.Imm > 15 {
		if probe {
			return 0, errRowDeclined
		}
		return 0, errorf("%s: operand %d is immediate %d, the upper nibble of the mantissa control is reserved and must be zero", in.Name, pos, op.Imm)
	}
	return byte(op.Imm), nil
}

// encodeAmdVec3Imm fills the three-vector form with a control immediate:
// imm, src1, src2, dest, the order the reference listings write it in.  An
// entry with Mem set takes the memory shape of the second source, xmm3/m16
// in the manual.  The destination takes the the explicit K write mask where the
// entry declares one, the packed and the scalar imm8-control forms the
// manual masks; VCMPSH writes an opmask destination, which no entry masks.
func (in ExtInstr) encodeAmdVec3Imm(ops []ExtOperand, probe bool) ([]byte, error) {
	class := amd64LengthClass(in.Bytes)
	imm, err := in.amd64Imm8(ops[0], 1, probe)
	if err != nil {
		return nil, err
	}
	if err := in.amd64Vector(ops[1], class, 2, probe); err != nil {
		return nil, err
	}
	dest, mask, zeroing, _, err := in.amd64WriteMask(ops[3], 4, probe)
	if err != nil {
		return nil, err
	}
	if in.Mem == 3 && ops[2].Kind == ExtMem {
		if err := in.amd64Vector(dest, class, 4, probe); err != nil {
			return nil, err
		}
		out, err := in.amd64MemBytes(in.Bytes, dest.Reg, ops[1].Reg, ops[2], 3, probe)
		if err != nil {
			return nil, err
		}
		if probe {
			return nil, nil
		}
		amd64ApplyMask(out, mask, zeroing)
		return append(out, imm), nil
	}
	if err := in.amd64Vector(ops[2], class, 3, probe); err != nil {
		return nil, err
	}
	if err := in.amd64Vector(dest, class, 4, probe); err != nil {
		return nil, err
	}
	if probe {
		return nil, nil
	}
	out := amd64Encode(in.Bytes, dest.Reg, ops[1].Reg, ops[2].Reg)
	amd64ApplyMask(out, mask, zeroing)
	return append(out, imm), nil
}

// encodeAmdVec2Imm fills the two-vector form with a control immediate: imm,
// src, dest, the packed imm8-control group.  An entry with Mem set takes the
// memory shape of the source, zmm2/m512 in the manual; the control byte
// rides after the ModR/M and its displacement bytes, the last byte of the
// word.
func (in ExtInstr) encodeAmdVec2Imm(ops []ExtOperand, probe bool) ([]byte, error) {
	class := amd64LengthClass(in.Bytes)
	imm, err := in.amd64Imm8(ops[0], 1, probe)
	if err != nil {
		return nil, err
	}
	dest, mask, zeroing, _, err := in.amd64WriteMask(ops[2], 3, probe)
	if err != nil {
		return nil, err
	}
	if in.Mem == 2 && ops[1].Kind == ExtMem {
		if err := in.amd64Vector(dest, class, 3, probe); err != nil {
			return nil, err
		}
		out, err := in.amd64MemBytes(in.Bytes, dest.Reg, -1, ops[1], 2, probe)
		if err != nil {
			return nil, err
		}
		if probe {
			return nil, nil
		}
		amd64ApplyMask(out, mask, zeroing)
		return append(out, imm), nil
	}
	if err := in.amd64Vector(ops[1], class, 2, probe); err != nil {
		return nil, err
	}
	if err := in.amd64Vector(dest, class, 3, probe); err != nil {
		return nil, err
	}
	if probe {
		return nil, nil
	}
	out := amd64Encode(in.Bytes, dest.Reg, -1, ops[1].Reg)
	amd64ApplyMask(out, mask, zeroing)
	return append(out, imm), nil
}

// encodeAmdMask2Imm fills the opmask-destination form with a control
// immediate: imm, src1, src2, dest.  An entry with Mem set takes the memory
// shape of the second source.  The destination takes the merge write mask
// alone, the the bare K spelling every opmask destination carries: the zeroing
// decoration belongs to no k destination, and the GNU assembler refuses it
// on the whole family ("unsupported masking", measured on as 2.46.1).
func (in ExtInstr) encodeAmdMask2Imm(ops []ExtOperand, probe bool) ([]byte, error) {
	class := amd64LengthClass(in.Bytes)
	imm, err := in.amd64Imm8(ops[0], 1, probe)
	if err != nil {
		return nil, err
	}
	if err := in.amd64Vector(ops[1], class, 2, probe); err != nil {
		return nil, err
	}
	dest, mask, zeroing, _, err := in.amd64WriteMask(ops[3], 4, probe)
	if err != nil {
		return nil, err
	}
	if zeroing {
		if probe {
			return nil, errRowDeclined
		}
		return nil, errorf("%s: operand 4 carries zeroing, the opmask destination takes the merge mask alone", in.Name)
	}
	if dest.Kind != ExtKReg {
		if probe {
			return nil, errRowDeclined
		}
		return nil, errorf("%s: operand 4 wants an opmask register, got %s", in.Name, dest.Kind)
	}
	if err := in.amd64PlainReg(dest, 7, 4, probe); err != nil {
		return nil, err
	}
	var out []byte
	if in.Mem == 3 && ops[2].Kind == ExtMem {
		out, err = in.amd64MemBytes(in.Bytes, dest.Reg, ops[1].Reg, ops[2], 3, probe)
		if err != nil {
			return nil, err
		}
		if probe {
			return nil, nil
		}
		amd64ApplyMask(out, mask, false)
		return append(out, imm), nil
	}
	if err := in.amd64Vector(ops[2], class, 3, probe); err != nil {
		return nil, err
	}
	if probe {
		return nil, nil
	}
	out = amd64Encode(in.Bytes, dest.Reg, ops[1].Reg, ops[2].Reg)
	amd64ApplyMask(out, mask, false)
	return append(out, imm), nil
}

// encodeAmdVexVec3Imm fills the VEX-encoded three-vector form with a
// control immediate: imm, src1, src2, dest, the VEX word the SM3 rounds
// carry.  The registers run 0..15 and the decorations are refused, the
// validators that gate every VEX row; the memory shape of the second
// source keeps the classic displacement choices amd64VexMemBytes lays.
func (in ExtInstr) encodeAmdVexVec3Imm(ops []ExtOperand, probe bool) ([]byte, error) {
	class := amd64VexLengthClass(in.Bytes)
	imm, err := in.amd64Imm8(ops[0], 1, probe)
	if err != nil {
		return nil, err
	}
	if err := in.amd64VexVector(ops[1], class, 2, probe); err != nil {
		return nil, err
	}
	dest, mask, zeroing, _, err := in.amd64WriteMask(ops[3], 4, probe)
	if err != nil {
		return nil, err
	}
	if in.Mem == 3 && ops[2].Kind == ExtMem {
		if err := in.amd64VexVector(dest, class, 4, probe); err != nil {
			return nil, err
		}
		out, err := in.amd64VexMemBytes(in.Bytes, dest.Reg, ops[1].Reg, ops[2], 3, probe)
		if err != nil {
			return nil, err
		}
		if probe {
			return nil, nil
		}
		amd64ApplyMask(out, mask, zeroing)
		return append(out, imm), nil
	}
	if err := in.amd64VexVector(ops[2], class, 3, probe); err != nil {
		return nil, err
	}
	if err := in.amd64VexVector(dest, class, 4, probe); err != nil {
		return nil, err
	}
	if probe {
		return nil, nil
	}
	out := amd64EncodeVex(in.Bytes, dest.Reg, ops[1].Reg, ops[2].Reg)
	amd64ApplyMask(out, mask, zeroing)
	return append(out, imm), nil
}

// encodeAmdMask1Imm fills the opmask-destination form with a control
// immediate and a single vector source: imm, src, dest.  VFPCLASSPH $123,
// Z2, K3 style, the class tests the AVX512-FP16 set carries over EVEX with
// no first source, so vvvv stays unused and the source rides the r/m field
// alone.  An entry with Mem set takes the memory shape of the source too,
// the m128, m256 and m512 the manual spells beside the broadcast factor the
// Bcast entries read by their FP16 element.  The destination takes the
// merge write mask alone, the K operand the local GNU assembler lays
// down while refusing the zeroing on every k destination ("unsupported
// masking", measured on as 2.46.1).
func (in ExtInstr) encodeAmdMask1Imm(ops []ExtOperand, probe bool) ([]byte, error) {
	class := amd64LengthClass(in.Bytes)
	imm, err := in.amd64Imm8(ops[0], 1, probe)
	if err != nil {
		return nil, err
	}
	dest, mask, zeroing, _, err := in.amd64WriteMask(ops[2], 3, probe)
	if err != nil {
		return nil, err
	}
	if zeroing {
		if probe {
			return nil, errRowDeclined
		}
		return nil, errorf("%s: operand 3 carries zeroing, the opmask destination takes the merge mask alone", in.Name)
	}
	if dest.Kind != ExtKReg {
		if probe {
			return nil, errRowDeclined
		}
		return nil, errorf("%s: operand 3 wants an opmask register, got %s", in.Name, dest.Kind)
	}
	if err := in.amd64PlainReg(dest, 7, 3, probe); err != nil {
		return nil, err
	}
	if in.Mem == 2 && ops[1].Kind == ExtMem {
		out, err := in.amd64MemBytes(in.Bytes, dest.Reg, -1, ops[1], 2, probe)
		if err != nil {
			return nil, err
		}
		if probe {
			return nil, nil
		}
		amd64ApplyMask(out, mask, false)
		return append(out, imm), nil
	}
	if err := in.amd64Vector(ops[1], class, 2, probe); err != nil {
		return nil, err
	}
	if probe {
		return nil, nil
	}
	out := amd64Encode(in.Bytes, dest.Reg, -1, ops[1].Reg)
	amd64ApplyMask(out, mask, false)
	return append(out, imm), nil
}

// ExtRoundingMode names the two-bit rounding mode the round control of
// VRNDSCALESH and VREDUCESH carries, indexed by imm8[1:0], the SDM's RC
// field encoding.
var ExtFP16RoundingModes = [4]string{
	"round to nearest (even)",
	"round down (toward -infinity)",
	"round up (toward +infinity)",
	"round toward zero (truncate)",
}

// ExtRounding names the rounding decoration an FP destination of the amd64
// layer carries, the SDM's .SAE and .RNE through .RTZ spellings.
// The decoration is the EVEX embedded rounding: EVEX.b, bit four of byte
// three, selects the rounding context, and EVEX.RC, the two bits above it
// that carry L'L in every other word, names the mode, in the very encoding
// the imm8 round control uses: 00 round to nearest even, 01 down toward
// negative infinity, 10 up toward positive infinity, 11 toward zero.  The
// L'L bits the template carries are cleared when the decoration applies,
// which is why only the 512-bit and the scalar forms take one: a word with
// an embedded mode has no vector length of its own to spell.  ExtRoundSAE
// suppresses the floating-point exceptions alone and leaves EVEX.RC zero;
// the entries that take it (Er) demand a mode, the entries that take SAE
// alone refuse every mode, exactly the split the manual's two decoration
// classes draw.
type ExtRounding uint8

// The rounding decorations, ExtRoundNone first as the zero value every
// undecorated destination carries.
const (
	// ExtRoundNone marks a destination without a rounding decoration: the
	// MXCSR rules govern the operation.
	ExtRoundNone ExtRounding = iota
	// ExtRoundSAE is .SAE: suppress all floating-point exceptions, no mode
	// named.
	ExtRoundSAE
	// ExtRoundNearest is .RNE: round to nearest, ties to even, EVEX.RC 00.
	ExtRoundNearest
	// ExtRoundDown is .RDN: round down toward negative infinity, EVEX.RC 01.
	ExtRoundDown
	// ExtRoundUp is .RUP: round up toward positive infinity, EVEX.RC 10.
	ExtRoundUp
	// ExtRoundTruncate is .RTZ: round toward zero, EVEX.RC 11.
	ExtRoundTruncate
)

// String returns the dotted spelling the decoration rides on the operand,
// the tail the layer's dotted grammar reads, for diagnostics.
func (r ExtRounding) String() string {
	switch r {
	case ExtRoundSAE:
		return ".SAE"
	case ExtRoundNearest:
		return ".RNE"
	case ExtRoundDown:
		return ".RDN"
	case ExtRoundUp:
		return ".RUP"
	case ExtRoundTruncate:
		return ".RTZ"
	default:
		return "no rounding control"
	}
}

// amd64RoundingBits lays the decoration's EVEX.RC encoding out: the four
// named modes in the SDM's RC field order, and .SAE, which names no mode,
// as the nearest-even bits the exception suppression shares.
func amd64RoundingBits(r ExtRounding) byte {
	switch r {
	case ExtRoundDown:
		return 1
	case ExtRoundUp:
		return 2
	case ExtRoundTruncate:
		return 3
	default:
		return 0
	}
}

// ExtRounded builds the rounded spelling of an FP destination, the explicit K operand,
// .RTZ beside it: the operation rounds by the named mode instead of the
// MXCSR, or suppresses its exceptions under .SAE.  The mode rides the
// destination operand beside the write mask, the two decorations the
// reference listings spell on the one line; they compose, EVEX.aaa and
// EVEX.z keeping their bits under EVEX.RC.
func ExtRounded(dest ExtOperand, mode ExtRounding) ExtOperand {
	dest.Round = mode
	return dest
}

// ExtFP16GetMantSigns names the sign control imm8[3:2] of the VGETMANTSH
// immediate, indexed by the field: the source's own sign, a forced positive,
// and the two encodings that yield the indefinite NaN on a negative source.
var ExtFP16GetMantSigns = [4]string{
	"the sign of the source",
	"positive",
	"the indefinite NaN when the source is negative",
	"the indefinite NaN when the source is negative",
}

// ExtFP16CmpPredicates names the 32 comparison predicates the VCMPSH
// immediate carries in imm8[4:0], in encoding order.  The SDM's own
// spellings are the fixed vocabulary of the predicate suffixes.
var ExtFP16CmpPredicates = [32]string{
	"EQ_OQ", "LT_OS", "LE_OS", "UNORD_Q", "NEQ_UQ", "NLT_US", "NLE_US", "ORD_Q",
	"EQ_UQ", "NGE_US", "NGT_US", "FALSE_OQ", "NEQ_OQ", "GE_OS", "GT_OS", "TRUE_UQ",
	"EQ_OS", "LT_OQ", "LE_OQ", "UNORD_S", "NEQ_US", "NLT_UQ", "NLE_UQ", "ORD_S",
	"EQ_US", "NGE_UQ", "NGT_UQ", "FALSE_OS", "NEQ_OS", "GE_OQ", "GT_OQ", "TRUE_US",
}

// ExtFP16ClassBits names the eight classes the VFPCLASSPH and VFPCLASSSH
// imm8 selects among, one bit per class in encoding order; a lane writes
// the destination bit when its value belongs to any class whose bit is set.
var ExtFP16ClassBits = [8]string{
	"QNaN", "SNaN", "positive zero", "negative zero",
	"positive infinity", "negative infinity", "denormal", "negative",
}

// encodeAmdVecGprVec fills the conversion form with a general-register
// source: src1, gpr, dest.  VCVTSI2SH X1, X2, EAX style.  An entry with Mem
// set takes the memory shape of the integer source, which the manual spells
// r/m32: the value converts straight out of memory.  The register form takes
// the rounding decoration the integer converts carry; the memory shape
// refuses one.
func (in ExtInstr) encodeAmdVecGprVec(ops []ExtOperand, probe bool) ([]byte, error) {
	class := amd64LengthClass(in.Bytes)
	if err := in.amd64Vector(ops[0], class, 1, probe); err != nil {
		return nil, err
	}
	dest, _, _, round, err := in.amd64WriteMask(ops[2], 3, probe)
	if err != nil {
		return nil, err
	}
	if in.Mem == 2 && ops[1].Kind == ExtMem {
		if round != ExtRoundNone {
			if probe {
				return nil, errRowDeclined
			}
			return nil, errorf("%s: the memory form takes no rounding control, the decoration belongs to the register form", in.Name)
		}
		if err := in.amd64Vector(dest, class, 3, probe); err != nil {
			return nil, err
		}
		return in.amd64MemBytes(in.Bytes, dest.Reg, ops[0].Reg, ops[1], 2, probe)
	}
	if err := in.amd64Gpr(ops[1], 2, probe); err != nil {
		return nil, err
	}
	if err := in.amd64Vector(dest, class, 3, probe); err != nil {
		return nil, err
	}
	if probe {
		return nil, nil
	}
	out := amd64Encode(in.Bytes, dest.Reg, ops[0].Reg, ops[1].Reg)
	amd64ApplyRounding(out, round)
	return out, nil
}

// amd64VecInReg reports whether the entry's ExtFormAmdVecGpr register form
// places its vector source in the ModR/M reg field and its general-register
// destination in r/m: the placement of the VMOVW store row, EVEX.128.66.MAP5.
// WIG 7E /r, which mirrors its 6E load twin in holding the vector in the reg
// field (vmovw %xmm1,%r12d = 62 d5 7d 08 7e cc, vmovw %xmm30,%r12d = 62 45
// 7d 08 7e f4, measured on as 2.46.1; the SDM spells the row r32/m16, xmm1).
// The converts of the same form, VCVTSH2SI and VCVTSH2USI on opcodes 2D and
// 79, place their general-register destination in the reg field and the
// vector source in r/m instead, the split this predicate names.
func (in ExtInstr) amd64VecInReg() bool {
	return in.Form == ExtFormAmdVecGpr && len(in.Bytes) > 4 && in.Bytes[4] == 0x7E
}

// encodeAmdGprPair fills the two-operand general-register forms: gpr, vec
// (the move into a vector register and the integer conversions) and vec, gpr
// (the move out of one).  The field assignment follows the family: the
// converts and the 6E load keep the destination in the reg field and the
// source in r/m, while the 7E store row, amd64VecInReg above, mirrors its
// load twin in holding the vector in the reg field and the general-register
// destination in r/m, the placement every tool reads the word with.  An
// entry with Mem set takes the memory shape of the vector source, the
// manual's m16 beside the register: the value converts straight out of
// memory.
func (in ExtInstr) encodeAmdGprPair(ops []ExtOperand, probe bool) ([]byte, error) {
	class := amd64LengthClass(in.Bytes)
	vecPos := 1
	if in.Form == ExtFormAmdVecGpr {
		vecPos = 0
	}
	if in.Mem == 1 && in.Form == ExtFormAmdVecGpr && ops[0].Kind == ExtMem {
		if err := in.amd64Gpr(ops[1], 2, probe); err != nil {
			return nil, err
		}
		return in.amd64MemBytes(in.Bytes, ops[1].Reg, -1, ops[0], 1, probe)
	}
	if err := in.amd64Vector(ops[vecPos], class, vecPos+1, probe); err != nil {
		return nil, err
	}
	if err := in.amd64Gpr(ops[1-vecPos], 2-vecPos, probe); err != nil {
		return nil, err
	}
	if in.amd64VecInReg() {
		if probe {
			return nil, nil
		}
		return amd64Encode(in.Bytes, ops[vecPos].Reg, -1, ops[1-vecPos].Reg), nil
	}
	if probe {
		return nil, nil
	}
	return amd64Encode(in.Bytes, ops[1].Reg, -1, ops[0].Reg), nil
}

// amd64LegacyGpr checks the general-register operand of a legacy row against
// the width its template names: the W demand is the template's own bit, laid
// in its REX slot where the emitted REX byte carries it, so the 32-bit and
// 64-bit rows of a family registered once per width validate apart.
func (in ExtInstr) amd64LegacyGpr(op ExtOperand, pos int, probe bool) error {
	want := ExtR32
	if amd64LegacyW(in.Bytes) {
		want = ExtR64
	}
	if op.Kind != want {
		if probe {
			return errRowDeclined
		}
		return errorf("%s: operand %d wants a %s, got %s", in.Name, pos, want, op.Kind)
	}
	return in.amd64PlainReg(op, 15, pos, probe)
}

// encodeAmdGprMem fills the register-to-memory store form of the legacy
// rows: gpr, mem, the MOVDIRI direct store and the RAO-INT read-modify
// writes.  The register rides the ModR/M reg field and the memory operand
// the r/m field with the classic displacement bytes, the row's REX.W demand
// and the registers' high bits building the REX byte the head lays between
// the mandatory prefix and the escape.
func (in ExtInstr) encodeAmdGprMem(ops []ExtOperand, probe bool) ([]byte, error) {
	if err := in.amd64LegacyGpr(ops[0], 1, probe); err != nil {
		return nil, err
	}
	return in.amd64LegacyMemBytes(in.Bytes, ops[0].Reg, ops[1], 2, probe)
}

// encodeAmdMemGpr fills the memory-to-register load form of the legacy rows:
// mem, gpr, the ENQCMD pair and MOVDIR64B, whose register is the address
// holder the manual spells beside its m512 source.  The memory source rides
// the r/m field and the register the reg field; no bit of the word names the
// register's width, and the 64-bit mode the layer serves takes the 64-bit
// spellings alone, the same refusal the local GNU assembler makes of the
// 32-bit names in 64-bit mode ("invalid register operand size", measured on
// as 2.46.1).
func (in ExtInstr) encodeAmdMemGpr(ops []ExtOperand, probe bool) ([]byte, error) {
	if ops[1].Kind != ExtR64 {
		if probe {
			return nil, errRowDeclined
		}
		return nil, errorf("%s: operand 2 wants a 64-bit general register, the width the 64-bit mode names and the encoding carries no bit for, got %s", in.Name, ops[1].Kind)
	}
	if err := in.amd64PlainReg(ops[1], 15, 2, probe); err != nil {
		return nil, err
	}
	return in.amd64LegacyMemBytes(in.Bytes, ops[1].Reg, ops[0], 1, probe)
}

// encodeAmdGpr2Mem fills the compare-and-add form of the CMPccXADD family:
// addend, cmp, mem, the memory destination the manual's !(11):rrr:bbb shape
// makes mandatory.  The addend rides VEX.vvvv, the compare value the ModR/M
// reg field and the destination the r/m field at the classic displacement
// choices, and the registers run 0..15 the way every VEX word names them,
// the width the row's W bit picks.
func (in ExtInstr) encodeAmdGpr2Mem(ops []ExtOperand, probe bool) ([]byte, error) {
	if err := in.amd64Gpr(ops[0], 1, probe); err != nil {
		return nil, err
	}
	if err := in.amd64Gpr(ops[1], 2, probe); err != nil {
		return nil, err
	}
	return in.amd64VexMemBytes(in.Bytes, ops[1].Reg, ops[0].Reg, ops[2], 3, probe)
}

// --- the amd64 AVX512-BF16 and VP2INTERSECT table -----------------------------

// amd64Extensions is the extended-instruction layer of amd64.  The encodings
// are transcribed from the Intel SDM instruction entries and cross-checked
// against binutils-gdb's assembler testsuite (gas/testsuite/gas/i386/
// avx512_bf16.d, avx512_bf16_vl.d and x86-64-vp2intersect.d), whose register
// forms the golden vectors in amd64_ext_test.go quote byte for byte.  Each
// template carries the fixed bits of one encoding with every register-derived
// bit zero: the map selection in byte one, the W bit, the mandatory prefix
// and the reserved one-bit in byte two, the vector length in byte three, and
// the ModR/M mod bits.
var amd64Extensions = []ExtInstr{
	// AVX512-BF16: the two-way packed single to BF16 conversion and the
	// dot product accumulate.  The prefixes differ inside the family, the
	// three-register convert carries F2 while the narrow convert and the dot
	// product carry F3, which the golden vectors pin byte for byte.  The
	// memory position of both converts takes the m32 broadcast factor the
	// SDM spells beside the plain vector, .16, .8 and .4 by
	// length on the three-register convert, .16, .8 and .4 on
	// the narrow one, the verdict GNU as 2.46.1 measures over the family
	// (its {1to2} and {1to32} spellings refuse, "unsupported broadcast").
	{Name: "VCVTNE2PS2BF16", Summary: "Convert two packed single-precision vectors to packed BF16, truncating",
		Bytes: []byte{0x62, 0x02, 0x07, 0x40, 0x72, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 4, Feature: ExtFeatureBF16,
		Ref: "Intel SDM Vol. 2C, VCVTNE2PS2BF16 (EVEX.NDS.512.F2.0F38.W0 72 /r, m512/m32bcst source)"},
	{Name: "VCVTNE2PS2BF16", Summary: "Convert two packed single-precision vectors to packed BF16, truncating",
		Bytes: []byte{0x62, 0x02, 0x07, 0x20, 0x72, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 4, Feature: ExtFeatureBF16,
		Ref: "Intel SDM Vol. 2C, VCVTNE2PS2BF16 (EVEX.NDS.256.F2.0F38.W0 72 /r, m256/m32bcst source)"},
	{Name: "VCVTNE2PS2BF16", Summary: "Convert two packed single-precision vectors to packed BF16, truncating",
		Bytes: []byte{0x62, 0x02, 0x07, 0x00, 0x72, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 4, Feature: ExtFeatureBF16,
		Ref: "Intel SDM Vol. 2C, VCVTNE2PS2BF16 (EVEX.NDS.128.F2.0F38.W0 72 /r, m128/m32bcst source)"},
	{Name: "VCVTNEPS2BF16", Summary: "Convert packed single precision to packed BF16, truncating, half-width destination",
		Bytes: []byte{0x62, 0x02, 0x06, 0x40, 0x72, 0xC0}, Form: ExtFormAmdVec2Half, Mem: 1, Mask: true, Bcast: true, Elem: 4, Feature: ExtFeatureBF16,
		Ref: "Intel SDM Vol. 2C, VCVTNEPS2BF16 (EVEX.512.F3.0F38.W0 72 /r, YMM destination, m512/m32bcst source)"},
	{Name: "VCVTNEPS2BF16", Summary: "Convert packed single precision to packed BF16, truncating, half-width destination",
		Bytes: []byte{0x62, 0x02, 0x06, 0x20, 0x72, 0xC0}, Form: ExtFormAmdVec2Half, Mem: 1, Mask: true, Bcast: true, Elem: 4, Feature: ExtFeatureBF16,
		Ref: "Intel SDM Vol. 2C, VCVTNEPS2BF16 (EVEX.256.F3.0F38.W0 72 /r, XMM destination, m256/m32bcst source)"},
	{Name: "VCVTNEPS2BF16", Summary: "Convert packed single precision to packed BF16, truncating, half-width destination",
		Bytes: []byte{0x62, 0x02, 0x06, 0x00, 0x72, 0xC0}, Form: ExtFormAmdVec2Half, Mem: 1, Mask: true, Bcast: true, Elem: 4, Feature: ExtFeatureBF16,
		Ref: "Intel SDM Vol. 2C, VCVTNEPS2BF16 (EVEX.128.F3.0F38.W0 72 /r, XMM destination, m128/m32bcst source)"},
	{Name: "VDPBF16PS", Summary: "Multiply BF16 pairs and accumulate the dot product into single precision",
		Bytes: []byte{0x62, 0x02, 0x06, 0x40, 0x52, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 4, Feature: ExtFeatureBF16,
		Ref: "Intel SDM Vol. 2C, VDPBF16PS (EVEX.NDS.512.F3.0F38.W0 52 /r)"},
	{Name: "VDPBF16PS", Summary: "Multiply BF16 pairs and accumulate the dot product into single precision",
		Bytes: []byte{0x62, 0x02, 0x06, 0x20, 0x52, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 4, Feature: ExtFeatureBF16,
		Ref: "Intel SDM Vol. 2C, VDPBF16PS (EVEX.NDS.256.F3.0F38.W0 52 /r)"},
	{Name: "VDPBF16PS", Summary: "Multiply BF16 pairs and accumulate the dot product into single precision",
		Bytes: []byte{0x62, 0x02, 0x06, 0x00, 0x52, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 4, Feature: ExtFeatureBF16,
		Ref: "Intel SDM Vol. 2C, VDPBF16PS (EVEX.NDS.128.F3.0F38.W0 52 /r)"},

	// AVX512-VP2INTERSECT: the pairwise intersection indices, one opmask
	// destination and two vector sources, EVEX.NDS.F2.0F38.  The instruction
	// takes no write mask of its own.  The second source reads zmm3/m512
	// with the broadcast factor the SDM's m32bcst and m64bcst spellings
	// carry: the plain memory words are the local GNU assembler's own
	// (2.46.1, vp2intersectd 0x8(%rip),%ymm2,%k2 = 62 f2 6f 28 68 15 08 00
	// 00 00, the absolute and index-only words beside them, measured
	// 2026-10-21), and the broadcast words are its own beside them
	// (vp2intersectd (%rcx){1to8},%ymm2,%k2 = 62 f2 6f 38 68 11, and the
	// {1to4}, {1to16} and vp2intersectq pairings, measured the same day and
	// re-measured on the 2.47.20260726 development snapshot the machine
	// carries beside 2.46.1): the "unsupported broadcast" refusal names a
	// class-mismatched pairing alone, {1to8} against an XMM destination and
	// kin, the pairing no row of the family takes.
	{Name: "VP2INTERSECTD", Summary: "Store the indices of the first pairwise intersections of two dword vectors",
		Bytes: []byte{0x62, 0x02, 0x07, 0x40, 0x68, 0xC0}, Form: ExtFormAmdMask2, Mem: 2, Bcast: true, Elem: 4, Feature: ExtFeatureVP2INTERSECT,
		Ref: "Intel SDM Vol. 2C, VP2INTERSECTD/VP2INTERSECTQ (EVEX.NDS.512.F2.0F38.W0 68 /r)"},
	{Name: "VP2INTERSECTD", Summary: "Store the indices of the first pairwise intersections of two dword vectors",
		Bytes: []byte{0x62, 0x02, 0x07, 0x20, 0x68, 0xC0}, Form: ExtFormAmdMask2, Mem: 2, Bcast: true, Elem: 4, Feature: ExtFeatureVP2INTERSECT,
		Ref: "Intel SDM Vol. 2C, VP2INTERSECTD/VP2INTERSECTQ (EVEX.NDS.256.F2.0F38.W0 68 /r)"},
	{Name: "VP2INTERSECTD", Summary: "Store the indices of the first pairwise intersections of two dword vectors",
		Bytes: []byte{0x62, 0x02, 0x07, 0x00, 0x68, 0xC0}, Form: ExtFormAmdMask2, Mem: 2, Bcast: true, Elem: 4, Feature: ExtFeatureVP2INTERSECT,
		Ref: "Intel SDM Vol. 2C, VP2INTERSECTD/VP2INTERSECTQ (EVEX.NDS.128.F2.0F38.W0 68 /r)"},
	{Name: "VP2INTERSECTQ", Summary: "Store the indices of the first pairwise intersections of two qword vectors",
		Bytes: []byte{0x62, 0x02, 0x87, 0x40, 0x68, 0xC0}, Form: ExtFormAmdMask2, Mem: 2, Bcast: true, Elem: 8, Feature: ExtFeatureVP2INTERSECT,
		Ref: "Intel SDM Vol. 2C, VP2INTERSECTD/VP2INTERSECTQ (EVEX.NDS.512.F2.0F38.W1 68 /r)"},
	{Name: "VP2INTERSECTQ", Summary: "Store the indices of the first pairwise intersections of two qword vectors",
		Bytes: []byte{0x62, 0x02, 0x87, 0x20, 0x68, 0xC0}, Form: ExtFormAmdMask2, Mem: 2, Bcast: true, Elem: 8, Feature: ExtFeatureVP2INTERSECT,
		Ref: "Intel SDM Vol. 2C, VP2INTERSECTD/VP2INTERSECTQ (EVEX.NDS.256.F2.0F38.W1 68 /r)"},
	{Name: "VP2INTERSECTQ", Summary: "Store the indices of the first pairwise intersections of two qword vectors",
		Bytes: []byte{0x62, 0x02, 0x87, 0x00, 0x68, 0xC0}, Form: ExtFormAmdMask2, Mem: 2, Bcast: true, Elem: 8, Feature: ExtFeatureVP2INTERSECT,
		Ref: "Intel SDM Vol. 2C, VP2INTERSECTD/VP2INTERSECTQ (EVEX.NDS.128.F2.0F38.W1 68 /r)"},

	// AVX512-FP16, the scalar core: move, arithmetic, compare and
	// conversion on one half-precision value in the low XMM lane, the
	// register forms of the manual's scalar entries.  The family lives in
	// the EVEX maps five and six the toolchain has never emitted, with the
	// mandatory prefixes the manual gives each entry; the golden vectors
	// pin every prefix byte for byte.  LIG encodes as L'L = 00, the XMM
	// class alone.  Every vector-register destination takes the the explicit K operand with the .Z tail
	// write mask, the register and the memory-load shapes both; the
	// compares, the integer converts and VMOVW take none, the SDM spelling
	// no EVEX.aaa for them and the GNU assembler refusing the decoration.
	{Name: "VMOVSH", Summary: "Move a scalar FP16 value",
		Bytes: []byte{0x62, 0x05, 0x06, 0x00, 0x10, 0xC0}, Form: ExtFormAmdVec3, Mask: true, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VMOVSH (EVEX.NDS.LIG.F3.MAP5.W0 10 /r)"},
	{Name: "VMOVSH", Summary: "Move a scalar FP16 value from memory into an XMM register",
		Bytes: []byte{0x62, 0x05, 0x06, 0x00, 0x10, 0xC0}, Form: ExtFormAmdMemVec, Mask: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VMOVSH (EVEX.LIG.F3.MAP5.W0 10 /r, m16 source)"},
	{Name: "VMOVSH", Summary: "Move a scalar FP16 value from an XMM register to memory",
		Bytes: []byte{0x62, 0x05, 0x06, 0x00, 0x11, 0xC0}, Form: ExtFormAmdVecMem, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VMOVSH (EVEX.LIG.F3.MAP5.W0 11 /r, m16 destination)"},
	{Name: "VMOVW", Summary: "Move a word between a general register and an XMM register",
		Bytes: []byte{0x62, 0x05, 0x05, 0x00, 0x6E, 0xC0}, Form: ExtFormAmdGprVec, Feature: ExtFeatureFP16, Wig: true,
		Ref: "Intel SDM Vol. 2C, VMOVW (EVEX.128.66.MAP5.WIG 6E /r)"},
	{Name: "VMOVW", Summary: "Move a word between an XMM register and a general register",
		Bytes: []byte{0x62, 0x05, 0x05, 0x00, 0x7E, 0xC0}, Form: ExtFormAmdVecGpr, Feature: ExtFeatureFP16, Wig: true,
		Ref: "Intel SDM Vol. 2C, VMOVW (EVEX.128.66.MAP5.WIG 7E /r)"},
	{Name: "VMOVW", Summary: "Move a word from memory into an XMM register",
		Bytes: []byte{0x62, 0x05, 0x05, 0x00, 0x6E, 0xC0}, Form: ExtFormAmdMemVec, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VMOVW (EVEX.128.66.MAP5.WIG 6E /r, m16 source)"},
	{Name: "VMOVW", Summary: "Move a word from an XMM register to memory",
		Bytes: []byte{0x62, 0x05, 0x05, 0x00, 0x7E, 0xC0}, Form: ExtFormAmdVecMem, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VMOVW (EVEX.128.66.MAP5.WIG 7E /r, m16 destination)"},
	{Name: "VADDSH", Summary: "Add scalar FP16 values",
		Bytes: []byte{0x62, 0x05, 0x06, 0x00, 0x58, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Er: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VADDSH (EVEX.NDS.LIG.F3.MAP5.W0 58 /r)"},
	{Name: "VSUBSH", Summary: "Subtract scalar FP16 values",
		Bytes: []byte{0x62, 0x05, 0x06, 0x00, 0x5C, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Er: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VSUBSH (EVEX.NDS.LIG.F3.MAP5.W0 5C /r)"},
	{Name: "VMULSH", Summary: "Multiply scalar FP16 values",
		Bytes: []byte{0x62, 0x05, 0x06, 0x00, 0x59, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Er: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VMULSH (EVEX.NDS.LIG.F3.MAP5.W0 59 /r)"},
	{Name: "VDIVSH", Summary: "Divide scalar FP16 values",
		Bytes: []byte{0x62, 0x05, 0x06, 0x00, 0x5E, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Er: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VDIVSH (EVEX.NDS.LIG.F3.MAP5.W0 5E /r)"},
	{Name: "VMINSH", Summary: "Return the minimum of scalar FP16 values",
		Bytes: []byte{0x62, 0x05, 0x06, 0x00, 0x5D, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Sae: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VMINSH (EVEX.NDS.LIG.F3.MAP5.W0 5D /r)"},
	{Name: "VMAXSH", Summary: "Return the maximum of scalar FP16 values",
		Bytes: []byte{0x62, 0x05, 0x06, 0x00, 0x5F, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Sae: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VMAXSH (EVEX.NDS.LIG.F3.MAP5.W0 5F /r)"},
	{Name: "VSQRTSH", Summary: "Compute the square root of a scalar FP16 value",
		Bytes: []byte{0x62, 0x05, 0x06, 0x00, 0x51, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Er: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VSQRTSH (EVEX.NDS.LIG.F3.MAP5.W0 51 /r)"},
	{Name: "VSCALEFSH", Summary: "Scale a scalar FP16 value by the ratio of two others",
		Bytes: []byte{0x62, 0x06, 0x05, 0x00, 0x2D, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Er: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VSCALEFSH (EVEX.NDS.LIG.66.MAP6.W0 2D /r)"},
	{Name: "VGETEXPSH", Summary: "Convert the exponent of a scalar FP16 value to an FP16 value",
		Bytes: []byte{0x62, 0x06, 0x05, 0x00, 0x43, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Sae: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VGETEXPSH (EVEX.NDS.LIG.66.MAP6.W0 43 /r)"},
	{Name: "VCOMISH", Summary: "Compare a scalar FP16 value and set EFLAGS",
		Bytes: []byte{0x62, 0x05, 0x04, 0x00, 0x2F, 0xC0}, Form: ExtFormAmdVec2, Mem: 1, Sae: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VCOMISH (EVEX.LIG.MAP5.W0 2F /r)"},
	{Name: "VUCOMISH", Summary: "Unordered-compare a scalar FP16 value and set EFLAGS",
		Bytes: []byte{0x62, 0x05, 0x04, 0x00, 0x2E, 0xC0}, Form: ExtFormAmdVec2, Mem: 1, Sae: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VUCOMISH (EVEX.LIG.MAP5.W0 2E /r)"},
	{Name: "VCVTSS2SH", Summary: "Convert one FP32 value to one FP16 value",
		Bytes: []byte{0x62, 0x05, 0x04, 0x00, 0x1D, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Er: true, Elem: 4, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VCVTSS2SH (EVEX.NDS.LIG.MAP5.W0 1D /r)"},
	{Name: "VCVTSH2SS", Summary: "Convert a low FP16 value to an FP32 value",
		Bytes: []byte{0x62, 0x06, 0x04, 0x00, 0x13, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VCVTSH2SS (EVEX.NDS.LIG.MAP6.W0 13 /r)"},
	{Name: "VCVTSH2SD", Summary: "Convert a low FP16 value to an FP64 value",
		Bytes: []byte{0x62, 0x05, 0x06, 0x00, 0x5A, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VCVTSH2SD (EVEX.NDS.LIG.F3.MAP5.W0 5A /r)"},
	{Name: "VCVTSD2SH", Summary: "Convert one FP64 value to one FP16 value",
		Bytes: []byte{0x62, 0x05, 0x87, 0x00, 0x5A, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Er: true, Elem: 8, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VCVTSD2SH (EVEX.NDS.LIG.F2.MAP5.W1 5A /r)"},
	{Name: "VCVTSI2SH", Summary: "Convert one signed 32-bit integer to one FP16 value",
		Bytes: []byte{0x62, 0x05, 0x06, 0x00, 0x2A, 0xC0}, Form: ExtFormAmdVecGprVec, Mem: 2, Er: true, Elem: 4, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VCVTSI2SH (EVEX.NDS.LIG.F3.MAP5.W0 2A /r)"},
	{Name: "VCVTSI2SH", Summary: "Convert one signed 64-bit integer to one FP16 value",
		Bytes: []byte{0x62, 0x05, 0x86, 0x00, 0x2A, 0xC0}, Form: ExtFormAmdVecGprVec, Mem: 2, Er: true, Elem: 8, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VCVTSI2SH (EVEX.NDS.LIG.F3.MAP5.W1 2A /r)"},
	// The Q companion of the integer converts, the spelling the 64-bit
	// memory statement needs: a plain memory statement names no width, the
	// layer resolves it to the W0 row and the GNU assembler lays the dword
	// word down for it, while the Q suffix forces the qword row (vcvtsi2shq
	// 0x8(%rcx),%xmm1,%xmm2 = 62 f5 f6 08 2a 51 01 and the register form
	// beside it, measured on as 2.46.1; objdump renders the W0 memory word
	// vcvtsi2shl and the register forms plain).
	{Name: "VCVTSI2SHQ", Summary: "Convert one signed 64-bit integer to one FP16 value, the qword memory source",
		Bytes: []byte{0x62, 0x05, 0x86, 0x00, 0x2A, 0xC0}, Form: ExtFormAmdVecGprVec, Mem: 2, Er: true, Elem: 8, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VCVTSI2SH (EVEX.NDS.LIG.F3.MAP5.W1 2A /r, m64 source, the width-suffixed spelling)"},
	{Name: "VCVTUSI2SH", Summary: "Convert one unsigned 32-bit integer to one FP16 value",
		Bytes: []byte{0x62, 0x05, 0x06, 0x00, 0x7B, 0xC0}, Form: ExtFormAmdVecGprVec, Mem: 2, Er: true, Elem: 4, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VCVTUSI2SH (EVEX.NDS.LIG.F3.MAP5.W0 7B /r)"},
	{Name: "VCVTUSI2SH", Summary: "Convert one unsigned 64-bit integer to one FP16 value",
		Bytes: []byte{0x62, 0x05, 0x86, 0x00, 0x7B, 0xC0}, Form: ExtFormAmdVecGprVec, Mem: 2, Er: true, Elem: 8, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VCVTUSI2SH (EVEX.NDS.LIG.F3.MAP5.W1 7B /r)"},
	{Name: "VCVTUSI2SHQ", Summary: "Convert one unsigned 64-bit integer to one FP16 value, the qword memory source",
		Bytes: []byte{0x62, 0x05, 0x86, 0x00, 0x7B, 0xC0}, Form: ExtFormAmdVecGprVec, Mem: 2, Er: true, Elem: 8, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VCVTUSI2SH (EVEX.NDS.LIG.F3.MAP5.W1 7B /r, m64 source, the width-suffixed spelling)"},
	{Name: "VCVTSH2SI", Summary: "Convert a low FP16 value to a signed 32-bit integer",
		Bytes: []byte{0x62, 0x05, 0x06, 0x00, 0x2D, 0xC0}, Form: ExtFormAmdVecGpr, Mem: 1, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VCVTSH2SI (EVEX.LIG.F3.MAP5.W0 2D /r)"},
	{Name: "VCVTSH2SI", Summary: "Convert a low FP16 value to a signed 64-bit integer",
		Bytes: []byte{0x62, 0x05, 0x86, 0x00, 0x2D, 0xC0}, Form: ExtFormAmdVecGpr, Mem: 1, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VCVTSH2SI (EVEX.LIG.F3.MAP5.W1 2D /r)"},
	{Name: "VCVTSH2USI", Summary: "Convert a low FP16 value to an unsigned 32-bit integer",
		Bytes: []byte{0x62, 0x05, 0x06, 0x00, 0x79, 0xC0}, Form: ExtFormAmdVecGpr, Mem: 1, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VCVTSH2USI (EVEX.LIG.F3.MAP5.W0 79 /r)"},
	{Name: "VCVTSH2USI", Summary: "Convert a low FP16 value to an unsigned 64-bit integer",
		Bytes: []byte{0x62, 0x05, 0x86, 0x00, 0x79, 0xC0}, Form: ExtFormAmdVecGpr, Mem: 1, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VCVTSH2USI (EVEX.LIG.F3.MAP5.W1 79 /r)"},

	// AVX512-FP16 packed arithmetic: the full ZMM lanes the scalar core
	// mirrors plus the VL forms, EVEX.NDS.MAP5 with no mandatory prefix,
	// rounding control left to MXCSR.  The 512-bit register forms are
	// quoted from x86-64-avx512_fp16.d, the 256- and 128-bit ones from
	// avx512_fp16_vl.d, on the same low registers the suite uses.
	{Name: "VADDPH", Summary: "Add packed FP16 values",
		Bytes: []byte{0x62, 0x05, 0x04, 0x40, 0x58, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Er: true, Bcast: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VADDPH (EVEX.NDS.512.MAP5.W0 58 /r)"},
	{Name: "VADDPH", Summary: "Add packed FP16 values",
		Bytes: []byte{0x62, 0x05, 0x04, 0x20, 0x58, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VADDPH (EVEX.NDS.256.MAP5.W0 58 /r)"},
	{Name: "VADDPH", Summary: "Add packed FP16 values",
		Bytes: []byte{0x62, 0x05, 0x04, 0x00, 0x58, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VADDPH (EVEX.NDS.128.MAP5.W0 58 /r)"},
	{Name: "VSUBPH", Summary: "Subtract packed FP16 values",
		Bytes: []byte{0x62, 0x05, 0x04, 0x40, 0x5C, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Er: true, Bcast: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VSUBPH (EVEX.NDS.512.MAP5.W0 5C /r)"},
	{Name: "VSUBPH", Summary: "Subtract packed FP16 values",
		Bytes: []byte{0x62, 0x05, 0x04, 0x20, 0x5C, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VSUBPH (EVEX.NDS.256.MAP5.W0 5C /r)"},
	{Name: "VSUBPH", Summary: "Subtract packed FP16 values",
		Bytes: []byte{0x62, 0x05, 0x04, 0x00, 0x5C, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VSUBPH (EVEX.NDS.128.MAP5.W0 5C /r)"},
	{Name: "VMULPH", Summary: "Multiply packed FP16 values",
		Bytes: []byte{0x62, 0x05, 0x04, 0x40, 0x59, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Er: true, Bcast: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VMULPH (EVEX.NDS.512.MAP5.W0 59 /r)"},
	{Name: "VMULPH", Summary: "Multiply packed FP16 values",
		Bytes: []byte{0x62, 0x05, 0x04, 0x20, 0x59, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VMULPH (EVEX.NDS.256.MAP5.W0 59 /r)"},
	{Name: "VMULPH", Summary: "Multiply packed FP16 values",
		Bytes: []byte{0x62, 0x05, 0x04, 0x00, 0x59, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VMULPH (EVEX.NDS.128.MAP5.W0 59 /r)"},
	{Name: "VDIVPH", Summary: "Divide packed FP16 values",
		Bytes: []byte{0x62, 0x05, 0x04, 0x40, 0x5E, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Er: true, Bcast: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VDIVPH (EVEX.NDS.512.MAP5.W0 5E /r)"},
	{Name: "VDIVPH", Summary: "Divide packed FP16 values",
		Bytes: []byte{0x62, 0x05, 0x04, 0x20, 0x5E, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VDIVPH (EVEX.NDS.256.MAP5.W0 5E /r)"},
	{Name: "VDIVPH", Summary: "Divide packed FP16 values",
		Bytes: []byte{0x62, 0x05, 0x04, 0x00, 0x5E, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VDIVPH (EVEX.NDS.128.MAP5.W0 5E /r)"},
	{Name: "VMINPH", Summary: "Return the minimum of packed FP16 values",
		Bytes: []byte{0x62, 0x05, 0x04, 0x40, 0x5D, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Sae: true, Bcast: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VMINPH (EVEX.NDS.512.MAP5.W0 5D /r)"},
	{Name: "VMINPH", Summary: "Return the minimum of packed FP16 values",
		Bytes: []byte{0x62, 0x05, 0x04, 0x20, 0x5D, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VMINPH (EVEX.NDS.256.MAP5.W0 5D /r)"},
	{Name: "VMINPH", Summary: "Return the minimum of packed FP16 values",
		Bytes: []byte{0x62, 0x05, 0x04, 0x00, 0x5D, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VMINPH (EVEX.NDS.128.MAP5.W0 5D /r)"},
	{Name: "VMAXPH", Summary: "Return the maximum of packed FP16 values",
		Bytes: []byte{0x62, 0x05, 0x04, 0x40, 0x5F, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Sae: true, Bcast: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VMAXPH (EVEX.NDS.512.MAP5.W0 5F /r)"},
	{Name: "VMAXPH", Summary: "Return the maximum of packed FP16 values",
		Bytes: []byte{0x62, 0x05, 0x04, 0x20, 0x5F, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VMAXPH (EVEX.NDS.256.MAP5.W0 5F /r)"},
	{Name: "VMAXPH", Summary: "Return the maximum of packed FP16 values",
		Bytes: []byte{0x62, 0x05, 0x04, 0x00, 0x5F, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VMAXPH (EVEX.NDS.128.MAP5.W0 5F /r)"},
	{Name: "VSQRTPH", Summary: "Compute the square root of packed FP16 values",
		Bytes: []byte{0x62, 0x05, 0x04, 0x40, 0x51, 0xC0}, Form: ExtFormAmdVec2, Mem: 1, Mask: true, Er: true, Bcast: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VSQRTPH (EVEX.512.MAP5.W0 51 /r)"},
	{Name: "VSQRTPH", Summary: "Compute the square root of packed FP16 values",
		Bytes: []byte{0x62, 0x05, 0x04, 0x20, 0x51, 0xC0}, Form: ExtFormAmdVec2, Mem: 1, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VSQRTPH (EVEX.256.MAP5.W0 51 /r)"},
	{Name: "VSQRTPH", Summary: "Compute the square root of packed FP16 values",
		Bytes: []byte{0x62, 0x05, 0x04, 0x00, 0x51, 0xC0}, Form: ExtFormAmdVec2, Mem: 1, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VSQRTPH (EVEX.128.MAP5.W0 51 /r)"},

	// AVX512-FP16 scalar, the imm8-control group: mantissa extraction,
	// reduction, rounding to fraction bits and the compare into an opmask.
	// Each carries its control byte as the leading immediate operand, the
	// order the reference listings write it in.  The controls live in map
	// 0F3A: the compare with the F3 prefix the manual gives the compare
	// family, the other three unprefixed.  The immediate layouts and their
	// tables are ExtFP16RoundingModes, ExtFP16GetMantSigns and
	// ExtFP16CmpPredicates above; the reserved upper nibble of the mantissa
	// control is refused rather than encoded.  The compare's opmask
	// destination takes the merge write mask, the {k2} spelling GNU as 2.46.1
	// lays down beside the zeroing it refuses on every k destination.
	{Name: "VCMPSH", Summary: "Compare scalar FP16 values into an opmask under an imm8 predicate",
		Bytes: []byte{0x62, 0x03, 0x06, 0x00, 0xC2, 0xC0}, Form: ExtFormAmdMask2Imm, Mem: 3, Mask: true, Elem: 2, Imm8: ExtImm8CmpPredicate, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VCMPSH (EVEX.LLIG.F3.0F3A.W0 C2 /r /ib)"},
	{Name: "VGETMANTSH", Summary: "Extract the normalised mantissa of a scalar FP16 value under an imm8 control",
		Bytes: []byte{0x62, 0x03, 0x04, 0x00, 0x27, 0xC0}, Form: ExtFormAmdVec3Imm, Mem: 3, Mask: true, Imm8: ExtImm8GetMant, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VGETMANTSH (EVEX.LLIG.NP.0F3A.W0 27 /r /ib)"},
	{Name: "VREDUCESH", Summary: "Reduce a scalar FP16 value by imm8 fraction bits under an imm8 round control",
		Bytes: []byte{0x62, 0x03, 0x04, 0x00, 0x57, 0xC0}, Form: ExtFormAmdVec3Imm, Mem: 3, Mask: true, Imm8: ExtImm8ScaleRound, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VREDUCESH (EVEX.LLIG.NP.0F3A.W0 57 /r /ib)"},
	{Name: "VRNDSCALESH", Summary: "Round a scalar FP16 value to imm8 fraction bits under an imm8 round control",
		Bytes: []byte{0x62, 0x03, 0x04, 0x00, 0x0A, 0xC0}, Form: ExtFormAmdVec3Imm, Mem: 3, Mask: true, Imm8: ExtImm8ScaleRound, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VRNDSCALESH (EVEX.LLIG.NP.0F3A.W0 0A /r /ib)"},

	// The packed compare into an opmask, the VL companion of the scalar one:
	// unprefixed on the same map-3 opcode, the vector lengths governing both
	// sources, whose memory shape carries the broadcast factor of the FP16
	// element.  Its encodings and decorations are the local GNU assembler's
	// own (2.46.1), which lays the family down row for row beside the merge
	// mask and refuses the zeroing on the k destination.  The predicate
	// immediate spans the whole byte: as 2.46.1 answers every value
	// 0x00..0xff with the same word, the immediate verbatim (swept
	// 2026-10-21), the SDM's CASE (imm8 & 0x1F) masking the field the bits
	// above ride.
	{Name: "VCMPPH", Summary: "Compare packed FP16 values into an opmask under an imm8 predicate",
		Bytes: []byte{0x62, 0x03, 0x04, 0x40, 0xC2, 0xC0}, Form: ExtFormAmdMask2Imm, Mem: 3, Mask: true, Bcast: true, Elem: 2, Imm8: ExtImm8CmpPredicate, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VCMPPH (EVEX.NDS.512.0F3A.W0 C2 /r /ib)"},
	{Name: "VCMPPH", Summary: "Compare packed FP16 values into an opmask under an imm8 predicate",
		Bytes: []byte{0x62, 0x03, 0x04, 0x20, 0xC2, 0xC0}, Form: ExtFormAmdMask2Imm, Mem: 3, Mask: true, Bcast: true, Elem: 2, Imm8: ExtImm8CmpPredicate, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VCMPPH (EVEX.NDS.256.0F3A.W0 C2 /r /ib)"},
	{Name: "VCMPPH", Summary: "Compare packed FP16 values into an opmask under an imm8 predicate",
		Bytes: []byte{0x62, 0x03, 0x04, 0x00, 0xC2, 0xC0}, Form: ExtFormAmdMask2Imm, Mem: 3, Mask: true, Bcast: true, Elem: 2, Imm8: ExtImm8CmpPredicate, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VCMPPH (EVEX.NDS.128.0F3A.W0 C2 /r /ib)"},

	// AVX512-FP16 packed conversions: the fourteen directions between the
	// FP16 lanes and the integer and double-precision companions, three
	// register widths each.  L'L names the governing operand, whose class the
	// form spells: the source on the narrowing converts (VCVTDQ2PH narrows
	// its dword source to the half-width destination, VCVTQQ2PH and VCVTPD2PH
	// to the quarter-width XMM destination), the destination on the widening
	// ones (VCVTPH2DQ widens its half-width source, VCVTPH2QQ and VCVTPH2PD
	// their quarter-width XMM source).  The FP16-to-integer directions round
	// and take Er on their 512-bit register forms; VCVTPH2PD widens exactly
	// and takes none.  The integer-to-FP16 sources read their elements from
	// memory under the broadcast factor, the FP16 sources their full-width
	// vectors; every destination is write-masked.  The encodings are
	// transcribed from the SDM entries and pinned byte for byte against the
	// local GNU assembler, whose 2.46 table matches the manual row for row.
	{Name: "VCVTPH2W", Summary: "Convert packed FP16 values to packed signed 16-bit integers",
		Bytes: []byte{0x62, 0x05, 0x05, 0x40, 0x7D, 0xC0}, Form: ExtFormAmdVec2, Mem: 1, Mask: true, Er: true, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VCVTPH2W (EVEX.512.66.MAP5.W0 7D /r)"},
	{Name: "VCVTPH2W", Summary: "Convert packed FP16 values to packed signed 16-bit integers",
		Bytes: []byte{0x62, 0x05, 0x05, 0x20, 0x7D, 0xC0}, Form: ExtFormAmdVec2, Mem: 1, Mask: true, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VCVTPH2W (EVEX.256.66.MAP5.W0 7D /r)"},
	{Name: "VCVTPH2W", Summary: "Convert packed FP16 values to packed signed 16-bit integers",
		Bytes: []byte{0x62, 0x05, 0x05, 0x00, 0x7D, 0xC0}, Form: ExtFormAmdVec2, Mem: 1, Mask: true, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VCVTPH2W (EVEX.128.66.MAP5.W0 7D /r)"},
	{Name: "VCVTPH2UW", Summary: "Convert packed FP16 values to packed unsigned 16-bit integers",
		Bytes: []byte{0x62, 0x05, 0x04, 0x40, 0x7D, 0xC0}, Form: ExtFormAmdVec2, Mem: 1, Mask: true, Er: true, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VCVTPH2UW (EVEX.512.NP.MAP5.W0 7D /r)"},
	{Name: "VCVTPH2UW", Summary: "Convert packed FP16 values to packed unsigned 16-bit integers",
		Bytes: []byte{0x62, 0x05, 0x04, 0x20, 0x7D, 0xC0}, Form: ExtFormAmdVec2, Mem: 1, Mask: true, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VCVTPH2UW (EVEX.256.NP.MAP5.W0 7D /r)"},
	{Name: "VCVTPH2UW", Summary: "Convert packed FP16 values to packed unsigned 16-bit integers",
		Bytes: []byte{0x62, 0x05, 0x04, 0x00, 0x7D, 0xC0}, Form: ExtFormAmdVec2, Mem: 1, Mask: true, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VCVTPH2UW (EVEX.128.NP.MAP5.W0 7D /r)"},
	{Name: "VCVTW2PH", Summary: "Convert packed signed 16-bit integers to packed FP16 values",
		Bytes: []byte{0x62, 0x05, 0x06, 0x40, 0x7D, 0xC0}, Form: ExtFormAmdVec2, Mem: 1, Mask: true, Er: true, Bcast: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VCVTW2PH (EVEX.512.F3.MAP5.W0 7D /r)"},
	{Name: "VCVTW2PH", Summary: "Convert packed signed 16-bit integers to packed FP16 values",
		Bytes: []byte{0x62, 0x05, 0x06, 0x20, 0x7D, 0xC0}, Form: ExtFormAmdVec2, Mem: 1, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VCVTW2PH (EVEX.256.F3.MAP5.W0 7D /r)"},
	{Name: "VCVTW2PH", Summary: "Convert packed signed 16-bit integers to packed FP16 values",
		Bytes: []byte{0x62, 0x05, 0x06, 0x00, 0x7D, 0xC0}, Form: ExtFormAmdVec2, Mem: 1, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VCVTW2PH (EVEX.128.F3.MAP5.W0 7D /r)"},
	{Name: "VCVTUW2PH", Summary: "Convert packed unsigned 16-bit integers to packed FP16 values",
		Bytes: []byte{0x62, 0x05, 0x07, 0x40, 0x7D, 0xC0}, Form: ExtFormAmdVec2, Mem: 1, Mask: true, Er: true, Bcast: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VCVTUW2PH (EVEX.512.F2.MAP5.W0 7D /r)"},
	{Name: "VCVTUW2PH", Summary: "Convert packed unsigned 16-bit integers to packed FP16 values",
		Bytes: []byte{0x62, 0x05, 0x07, 0x20, 0x7D, 0xC0}, Form: ExtFormAmdVec2, Mem: 1, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VCVTUW2PH (EVEX.256.F2.MAP5.W0 7D /r)"},
	{Name: "VCVTUW2PH", Summary: "Convert packed unsigned 16-bit integers to packed FP16 values",
		Bytes: []byte{0x62, 0x05, 0x07, 0x00, 0x7D, 0xC0}, Form: ExtFormAmdVec2, Mem: 1, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VCVTUW2PH (EVEX.128.F2.MAP5.W0 7D /r)"},
	{Name: "VCVTPH2DQ", Summary: "Convert packed FP16 values to packed signed 32-bit integers, widened",
		Bytes: []byte{0x62, 0x05, 0x05, 0x40, 0x5B, 0xC0}, Form: ExtFormAmdVec2Wide, Mem: 1, Mask: true, Er: true, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VCVTPH2DQ (EVEX.512.66.MAP5.W0 5B /r, half-width source)"},
	{Name: "VCVTPH2DQ", Summary: "Convert packed FP16 values to packed signed 32-bit integers, widened",
		Bytes: []byte{0x62, 0x05, 0x05, 0x20, 0x5B, 0xC0}, Form: ExtFormAmdVec2Wide, Mem: 1, Mask: true, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VCVTPH2DQ (EVEX.256.66.MAP5.W0 5B /r, half-width source)"},
	{Name: "VCVTPH2DQ", Summary: "Convert packed FP16 values to packed signed 32-bit integers, widened",
		Bytes: []byte{0x62, 0x05, 0x05, 0x00, 0x5B, 0xC0}, Form: ExtFormAmdVec2Wide, Mem: 1, Mask: true, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VCVTPH2DQ (EVEX.128.66.MAP5.W0 5B /r, half-width source)"},
	{Name: "VCVTPH2UDQ", Summary: "Convert packed FP16 values to packed unsigned 32-bit integers, widened",
		Bytes: []byte{0x62, 0x05, 0x04, 0x40, 0x79, 0xC0}, Form: ExtFormAmdVec2Wide, Mem: 1, Mask: true, Er: true, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VCVTPH2UDQ (EVEX.512.NP.MAP5.W0 79 /r, half-width source)"},
	{Name: "VCVTPH2UDQ", Summary: "Convert packed FP16 values to packed unsigned 32-bit integers, widened",
		Bytes: []byte{0x62, 0x05, 0x04, 0x20, 0x79, 0xC0}, Form: ExtFormAmdVec2Wide, Mem: 1, Mask: true, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VCVTPH2UDQ (EVEX.256.NP.MAP5.W0 79 /r, half-width source)"},
	{Name: "VCVTPH2UDQ", Summary: "Convert packed FP16 values to packed unsigned 32-bit integers, widened",
		Bytes: []byte{0x62, 0x05, 0x04, 0x00, 0x79, 0xC0}, Form: ExtFormAmdVec2Wide, Mem: 1, Mask: true, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VCVTPH2UDQ (EVEX.128.NP.MAP5.W0 79 /r, half-width source)"},
	{Name: "VCVTDQ2PH", Summary: "Convert packed signed 32-bit integers to packed FP16 values, half-width destination",
		Bytes: []byte{0x62, 0x05, 0x04, 0x40, 0x5B, 0xC0}, Form: ExtFormAmdVec2Half, Mem: 1, Mask: true, Er: true, Bcast: true, Elem: 4, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VCVTDQ2PH (EVEX.512.NP.MAP5.W0 5B /r, YMM destination)"},
	{Name: "VCVTDQ2PH", Summary: "Convert packed signed 32-bit integers to packed FP16 values, half-width destination",
		Bytes: []byte{0x62, 0x05, 0x04, 0x20, 0x5B, 0xC0}, Form: ExtFormAmdVec2Half, Mem: 1, Mask: true, Bcast: true, Elem: 4, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VCVTDQ2PH (EVEX.256.NP.MAP5.W0 5B /r, XMM destination)"},
	{Name: "VCVTDQ2PH", Summary: "Convert packed signed 32-bit integers to packed FP16 values, half-width destination",
		Bytes: []byte{0x62, 0x05, 0x04, 0x00, 0x5B, 0xC0}, Form: ExtFormAmdVec2Half, Mem: 1, Mask: true, Bcast: true, Elem: 4, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VCVTDQ2PH (EVEX.128.NP.MAP5.W0 5B /r, XMM destination)"},

	// The length-suffixed spellings of the narrowing conversions, the
	// companions the memory statements need: a plain memory statement of a
	// family whose destination is the XMM class at two or three lengths
	// names no length, the destination register the statement spells being
	// the same word either way, and the local GNU assembler (2.46.1) refuses
	// it ("operand size mismatch for `vcvtdq2ph'", re-measured 2026-10-22
	// on the whole set) while taking the suffixed spelling (vcvtdq2phx
	// 0x10(%rcx),%xmm2 = 62 f5 7c 08 5b 51 01, vcvtdq2phy beside it,
	// measured 2026-10-21).  The assembler's plain-memory gate refuses the
	// same statements with the oracle's sentence, the ambiguity the shared
	// probe Amd64ExtPlainAmbiguous names.  The suffix letter names the
	// governing length the memory operand cannot: X and Y exist where a
	// wider row of the family shares the XMM destination (the 512-bit
	// memory form's YMM destination names itself, so no DQ2PHZ row exists
	// and the oracle carries no vcvtdq2phz spelling either), Z where every
	// row's destination stays the XMM class, and the FP8
	// families follow the same split.  Every suffixed row shares its plain
	// twin's template and flags: the register form is the same word the
	// plain spelling takes (the suffix drops off it, objdump 2.46.1
	// rendering vcvtdq2phx %xmm1,%xmm2 plain), and only the memory
	// statement resolves the row.
	{Name: "VCVTDQ2PHX", Summary: "Convert packed signed 32-bit integers to packed FP16 values, the 128-bit memory source",
		Bytes: []byte{0x62, 0x05, 0x04, 0x00, 0x5B, 0xC0}, Form: ExtFormAmdVec2Half, Mem: 1, Mask: true, Bcast: true, Elem: 4, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VCVTDQ2PH (EVEX.128.NP.MAP5.W0 5B /r, m128 source, the length-suffixed spelling)"},
	{Name: "VCVTDQ2PHY", Summary: "Convert packed signed 32-bit integers to packed FP16 values, the 256-bit memory source",
		Bytes: []byte{0x62, 0x05, 0x04, 0x20, 0x5B, 0xC0}, Form: ExtFormAmdVec2Half, Mem: 1, Mask: true, Bcast: true, Elem: 4, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VCVTDQ2PH (EVEX.256.NP.MAP5.W0 5B /r, m256 source, the length-suffixed spelling)"},
	{Name: "VCVTUDQ2PH", Summary: "Convert packed unsigned 32-bit integers to packed FP16 values, half-width destination",
		Bytes: []byte{0x62, 0x05, 0x07, 0x40, 0x7A, 0xC0}, Form: ExtFormAmdVec2Half, Mem: 1, Mask: true, Er: true, Bcast: true, Elem: 4, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VCVTUDQ2PH (EVEX.512.F2.MAP5.W0 7A /r, YMM destination)"},
	{Name: "VCVTUDQ2PH", Summary: "Convert packed unsigned 32-bit integers to packed FP16 values, half-width destination",
		Bytes: []byte{0x62, 0x05, 0x07, 0x20, 0x7A, 0xC0}, Form: ExtFormAmdVec2Half, Mem: 1, Mask: true, Bcast: true, Elem: 4, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VCVTUDQ2PH (EVEX.256.F2.MAP5.W0 7A /r, XMM destination)"},
	{Name: "VCVTUDQ2PH", Summary: "Convert packed unsigned 32-bit integers to packed FP16 values, half-width destination",
		Bytes: []byte{0x62, 0x05, 0x07, 0x00, 0x7A, 0xC0}, Form: ExtFormAmdVec2Half, Mem: 1, Mask: true, Bcast: true, Elem: 4, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VCVTUDQ2PH (EVEX.128.F2.MAP5.W0 7A /r, XMM destination)"},
	{Name: "VCVTUDQ2PHX", Summary: "Convert packed unsigned 32-bit integers to packed FP16 values, the 128-bit memory source",
		Bytes: []byte{0x62, 0x05, 0x07, 0x00, 0x7A, 0xC0}, Form: ExtFormAmdVec2Half, Mem: 1, Mask: true, Bcast: true, Elem: 4, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VCVTUDQ2PH (EVEX.128.F2.MAP5.W0 7A /r, m128 source, the length-suffixed spelling)"},
	{Name: "VCVTUDQ2PHY", Summary: "Convert packed unsigned 32-bit integers to packed FP16 values, the 256-bit memory source",
		Bytes: []byte{0x62, 0x05, 0x07, 0x20, 0x7A, 0xC0}, Form: ExtFormAmdVec2Half, Mem: 1, Mask: true, Bcast: true, Elem: 4, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VCVTUDQ2PH (EVEX.256.F2.MAP5.W0 7A /r, m256 source, the length-suffixed spelling)"},
	{Name: "VCVTPH2QQ", Summary: "Convert packed FP16 values to packed signed 64-bit integers, widened",
		Bytes: []byte{0x62, 0x05, 0x05, 0x40, 0x7B, 0xC0}, Form: ExtFormAmdVec2Quarter, Mem: 1, Mask: true, Er: true, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VCVTPH2QQ (EVEX.512.66.MAP5.W0 7B /r, quarter-width source)"},
	{Name: "VCVTPH2QQ", Summary: "Convert packed FP16 values to packed signed 64-bit integers, widened",
		Bytes: []byte{0x62, 0x05, 0x05, 0x20, 0x7B, 0xC0}, Form: ExtFormAmdVec2Quarter, Mem: 1, Mask: true, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VCVTPH2QQ (EVEX.256.66.MAP5.W0 7B /r, quarter-width source)"},
	{Name: "VCVTPH2QQ", Summary: "Convert packed FP16 values to packed signed 64-bit integers, widened",
		Bytes: []byte{0x62, 0x05, 0x05, 0x00, 0x7B, 0xC0}, Form: ExtFormAmdVec2Quarter, Mem: 1, Mask: true, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VCVTPH2QQ (EVEX.128.66.MAP5.W0 7B /r, quarter-width source)"},
	{Name: "VCVTPH2UQQ", Summary: "Convert packed FP16 values to packed unsigned 64-bit integers, widened",
		Bytes: []byte{0x62, 0x05, 0x05, 0x40, 0x79, 0xC0}, Form: ExtFormAmdVec2Quarter, Mem: 1, Mask: true, Er: true, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VCVTPH2UQQ (EVEX.512.66.MAP5.W0 79 /r, quarter-width source)"},
	{Name: "VCVTPH2UQQ", Summary: "Convert packed FP16 values to packed unsigned 64-bit integers, widened",
		Bytes: []byte{0x62, 0x05, 0x05, 0x20, 0x79, 0xC0}, Form: ExtFormAmdVec2Quarter, Mem: 1, Mask: true, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VCVTPH2UQQ (EVEX.256.66.MAP5.W0 79 /r, quarter-width source)"},
	{Name: "VCVTPH2UQQ", Summary: "Convert packed FP16 values to packed unsigned 64-bit integers, widened",
		Bytes: []byte{0x62, 0x05, 0x05, 0x00, 0x79, 0xC0}, Form: ExtFormAmdVec2Quarter, Mem: 1, Mask: true, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VCVTPH2UQQ (EVEX.128.66.MAP5.W0 79 /r, quarter-width source)"},
	{Name: "VCVTQQ2PH", Summary: "Convert packed signed 64-bit integers to packed FP16 values, quarter-width destination",
		Bytes: []byte{0x62, 0x05, 0x84, 0x40, 0x5B, 0xC0}, Form: ExtFormAmdVec2ToQuarter, Mem: 1, Mask: true, Er: true, Bcast: true, Elem: 8, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VCVTQQ2PH (EVEX.512.NP.MAP5.W1 5B /r, XMM destination)"},
	{Name: "VCVTQQ2PH", Summary: "Convert packed signed 64-bit integers to packed FP16 values, quarter-width destination",
		Bytes: []byte{0x62, 0x05, 0x84, 0x20, 0x5B, 0xC0}, Form: ExtFormAmdVec2ToQuarter, Mem: 1, Mask: true, Bcast: true, Elem: 8, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VCVTQQ2PH (EVEX.256.NP.MAP5.W1 5B /r, XMM destination)"},
	{Name: "VCVTQQ2PH", Summary: "Convert packed signed 64-bit integers to packed FP16 values, quarter-width destination",
		Bytes: []byte{0x62, 0x05, 0x84, 0x00, 0x5B, 0xC0}, Form: ExtFormAmdVec2ToQuarter, Mem: 1, Mask: true, Bcast: true, Elem: 8, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VCVTQQ2PH (EVEX.128.NP.MAP5.W1 5B /r, XMM destination)"},
	// Every VCVTQQ2PH destination stays the XMM class, so all three memory
	// lengths need their suffix (the GNU assembler takes vcvtqq2phx, -y
	// and -z alike, the X and Z words quoted in the goldens).
	{Name: "VCVTQQ2PHX", Summary: "Convert packed signed 64-bit integers to packed FP16 values, the 128-bit memory source",
		Bytes: []byte{0x62, 0x05, 0x84, 0x00, 0x5B, 0xC0}, Form: ExtFormAmdVec2ToQuarter, Mem: 1, Mask: true, Bcast: true, Elem: 8, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VCVTQQ2PH (EVEX.128.NP.MAP5.W1 5B /r, m128 source, the length-suffixed spelling)"},
	{Name: "VCVTQQ2PHY", Summary: "Convert packed signed 64-bit integers to packed FP16 values, the 256-bit memory source",
		Bytes: []byte{0x62, 0x05, 0x84, 0x20, 0x5B, 0xC0}, Form: ExtFormAmdVec2ToQuarter, Mem: 1, Mask: true, Bcast: true, Elem: 8, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VCVTQQ2PH (EVEX.256.NP.MAP5.W1 5B /r, m256 source, the length-suffixed spelling)"},
	{Name: "VCVTQQ2PHZ", Summary: "Convert packed signed 64-bit integers to packed FP16 values, the 512-bit memory source",
		Bytes: []byte{0x62, 0x05, 0x84, 0x40, 0x5B, 0xC0}, Form: ExtFormAmdVec2ToQuarter, Mem: 1, Mask: true, Bcast: true, Elem: 8, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VCVTQQ2PH (EVEX.512.NP.MAP5.W1 5B /r, m512 source, the length-suffixed spelling)"},
	{Name: "VCVTUQQ2PH", Summary: "Convert packed unsigned 64-bit integers to packed FP16 values, quarter-width destination",
		Bytes: []byte{0x62, 0x05, 0x87, 0x40, 0x7A, 0xC0}, Form: ExtFormAmdVec2ToQuarter, Mem: 1, Mask: true, Er: true, Bcast: true, Elem: 8, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VCVTUQQ2PH (EVEX.512.F2.MAP5.W1 7A /r, XMM destination)"},
	{Name: "VCVTUQQ2PH", Summary: "Convert packed unsigned 64-bit integers to packed FP16 values, quarter-width destination",
		Bytes: []byte{0x62, 0x05, 0x87, 0x20, 0x7A, 0xC0}, Form: ExtFormAmdVec2ToQuarter, Mem: 1, Mask: true, Bcast: true, Elem: 8, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VCVTUQQ2PH (EVEX.256.F2.MAP5.W1 7A /r, XMM destination)"},
	{Name: "VCVTUQQ2PH", Summary: "Convert packed unsigned 64-bit integers to packed FP16 values, quarter-width destination",
		Bytes: []byte{0x62, 0x05, 0x87, 0x00, 0x7A, 0xC0}, Form: ExtFormAmdVec2ToQuarter, Mem: 1, Mask: true, Bcast: true, Elem: 8, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VCVTUQQ2PH (EVEX.128.F2.MAP5.W1 7A /r, XMM destination)"},
	{Name: "VCVTUQQ2PHX", Summary: "Convert packed unsigned 64-bit integers to packed FP16 values, the 128-bit memory source",
		Bytes: []byte{0x62, 0x05, 0x87, 0x00, 0x7A, 0xC0}, Form: ExtFormAmdVec2ToQuarter, Mem: 1, Mask: true, Bcast: true, Elem: 8, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VCVTUQQ2PH (EVEX.128.F2.MAP5.W1 7A /r, m128 source, the length-suffixed spelling)"},
	{Name: "VCVTUQQ2PHY", Summary: "Convert packed unsigned 64-bit integers to packed FP16 values, the 256-bit memory source",
		Bytes: []byte{0x62, 0x05, 0x87, 0x20, 0x7A, 0xC0}, Form: ExtFormAmdVec2ToQuarter, Mem: 1, Mask: true, Bcast: true, Elem: 8, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VCVTUQQ2PH (EVEX.256.F2.MAP5.W1 7A /r, m256 source, the length-suffixed spelling)"},
	{Name: "VCVTUQQ2PHZ", Summary: "Convert packed unsigned 64-bit integers to packed FP16 values, the 512-bit memory source",
		Bytes: []byte{0x62, 0x05, 0x87, 0x40, 0x7A, 0xC0}, Form: ExtFormAmdVec2ToQuarter, Mem: 1, Mask: true, Bcast: true, Elem: 8, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VCVTUQQ2PH (EVEX.512.F2.MAP5.W1 7A /r, m512 source, the length-suffixed spelling)"},
	{Name: "VCVTPH2PD", Summary: "Convert packed FP16 values to packed double-precision values, widened exactly",
		Bytes: []byte{0x62, 0x05, 0x04, 0x40, 0x5A, 0xC0}, Form: ExtFormAmdVec2Quarter, Mem: 1, Mask: true, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VCVTPH2PD (EVEX.512.NP.MAP5.W0 5A /r, quarter-width source)"},
	{Name: "VCVTPH2PD", Summary: "Convert packed FP16 values to packed double-precision values, widened exactly",
		Bytes: []byte{0x62, 0x05, 0x04, 0x20, 0x5A, 0xC0}, Form: ExtFormAmdVec2Quarter, Mem: 1, Mask: true, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VCVTPH2PD (EVEX.256.NP.MAP5.W0 5A /r, quarter-width source)"},
	{Name: "VCVTPH2PD", Summary: "Convert packed FP16 values to packed double-precision values, widened exactly",
		Bytes: []byte{0x62, 0x05, 0x04, 0x00, 0x5A, 0xC0}, Form: ExtFormAmdVec2Quarter, Mem: 1, Mask: true, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VCVTPH2PD (EVEX.128.NP.MAP5.W0 5A /r, quarter-width source)"},
	{Name: "VCVTPD2PH", Summary: "Convert packed double-precision values to packed FP16 values, quarter-width destination",
		Bytes: []byte{0x62, 0x05, 0x85, 0x40, 0x5A, 0xC0}, Form: ExtFormAmdVec2ToQuarter, Mem: 1, Mask: true, Er: true, Bcast: true, Elem: 8, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VCVTPD2PH (EVEX.512.66.MAP5.W1 5A /r, XMM destination)"},
	{Name: "VCVTPD2PH", Summary: "Convert packed double-precision values to packed FP16 values, quarter-width destination",
		Bytes: []byte{0x62, 0x05, 0x85, 0x20, 0x5A, 0xC0}, Form: ExtFormAmdVec2ToQuarter, Mem: 1, Mask: true, Bcast: true, Elem: 8, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VCVTPD2PH (EVEX.256.66.MAP5.W1 5A /r, XMM destination)"},
	{Name: "VCVTPD2PH", Summary: "Convert packed double-precision values to packed FP16 values, quarter-width destination",
		Bytes: []byte{0x62, 0x05, 0x85, 0x00, 0x5A, 0xC0}, Form: ExtFormAmdVec2ToQuarter, Mem: 1, Mask: true, Bcast: true, Elem: 8, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VCVTPD2PH (EVEX.128.66.MAP5.W1 5A /r, XMM destination)"},
	{Name: "VCVTPD2PHX", Summary: "Convert packed double-precision values to packed FP16 values, the 128-bit memory source",
		Bytes: []byte{0x62, 0x05, 0x85, 0x00, 0x5A, 0xC0}, Form: ExtFormAmdVec2ToQuarter, Mem: 1, Mask: true, Bcast: true, Elem: 8, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VCVTPD2PH (EVEX.128.66.MAP5.W1 5A /r, m128 source, the length-suffixed spelling)"},
	{Name: "VCVTPD2PHY", Summary: "Convert packed double-precision values to packed FP16 values, the 256-bit memory source",
		Bytes: []byte{0x62, 0x05, 0x85, 0x20, 0x5A, 0xC0}, Form: ExtFormAmdVec2ToQuarter, Mem: 1, Mask: true, Bcast: true, Elem: 8, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VCVTPD2PH (EVEX.256.66.MAP5.W1 5A /r, m256 source, the length-suffixed spelling)"},
	{Name: "VCVTPD2PHZ", Summary: "Convert packed double-precision values to packed FP16 values, the 512-bit memory source",
		Bytes: []byte{0x62, 0x05, 0x85, 0x40, 0x5A, 0xC0}, Form: ExtFormAmdVec2ToQuarter, Mem: 1, Mask: true, Bcast: true, Elem: 8, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VCVTPD2PH (EVEX.512.66.MAP5.W1 5A /r, m512 source, the length-suffixed spelling)"},

	// AVX512-FP16 packed, the imm8-control group: the packed mirror of the
	// scalar core's mantissa extraction, reduction and rounding to fraction
	// bits, one control byte over every lane of the vector.  The controls
	// share the immediate layouts and the tables the scalar entries carry,
	// ExtImm8ScaleRound and ExtImm8GetMant, the reserved upper nibble of the
	// mantissa control refused rather than encoded.  The sources read from
	// memory full-width, no broadcast: the control governs the lanes, not a
	// splatted element.
	{Name: "VRNDSCALEPH", Summary: "Round packed FP16 values to imm8 fraction bits under an imm8 round control",
		Bytes: []byte{0x62, 0x03, 0x04, 0x40, 0x08, 0xC0}, Form: ExtFormAmdVec2Imm, Mem: 2, Mask: true, Imm8: ExtImm8ScaleRound, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VRNDSCALEPH (EVEX.512.NP.0F3A.W0 08 /r /ib)"},
	{Name: "VRNDSCALEPH", Summary: "Round packed FP16 values to imm8 fraction bits under an imm8 round control",
		Bytes: []byte{0x62, 0x03, 0x04, 0x20, 0x08, 0xC0}, Form: ExtFormAmdVec2Imm, Mem: 2, Mask: true, Imm8: ExtImm8ScaleRound, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VRNDSCALEPH (EVEX.256.NP.0F3A.W0 08 /r /ib)"},
	{Name: "VRNDSCALEPH", Summary: "Round packed FP16 values to imm8 fraction bits under an imm8 round control",
		Bytes: []byte{0x62, 0x03, 0x04, 0x00, 0x08, 0xC0}, Form: ExtFormAmdVec2Imm, Mem: 2, Mask: true, Imm8: ExtImm8ScaleRound, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VRNDSCALEPH (EVEX.128.NP.0F3A.W0 08 /r /ib)"},
	{Name: "VREDUCEPH", Summary: "Reduce packed FP16 values by imm8 fraction bits under an imm8 round control",
		Bytes: []byte{0x62, 0x03, 0x04, 0x40, 0x56, 0xC0}, Form: ExtFormAmdVec2Imm, Mem: 2, Mask: true, Imm8: ExtImm8ScaleRound, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VREDUCEPH (EVEX.512.NP.0F3A.W0 56 /r /ib)"},
	{Name: "VREDUCEPH", Summary: "Reduce packed FP16 values by imm8 fraction bits under an imm8 round control",
		Bytes: []byte{0x62, 0x03, 0x04, 0x20, 0x56, 0xC0}, Form: ExtFormAmdVec2Imm, Mem: 2, Mask: true, Imm8: ExtImm8ScaleRound, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VREDUCEPH (EVEX.256.NP.0F3A.W0 56 /r /ib)"},
	{Name: "VREDUCEPH", Summary: "Reduce packed FP16 values by imm8 fraction bits under an imm8 round control",
		Bytes: []byte{0x62, 0x03, 0x04, 0x00, 0x56, 0xC0}, Form: ExtFormAmdVec2Imm, Mem: 2, Mask: true, Imm8: ExtImm8ScaleRound, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VREDUCEPH (EVEX.128.NP.0F3A.W0 56 /r /ib)"},
	{Name: "VGETMANTPH", Summary: "Extract the normalised mantissas of packed FP16 values under an imm8 control",
		Bytes: []byte{0x62, 0x03, 0x04, 0x40, 0x26, 0xC0}, Form: ExtFormAmdVec2Imm, Mem: 2, Mask: true, Imm8: ExtImm8GetMant, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VGETMANTPH (EVEX.512.NP.0F3A.W0 26 /r /ib)"},
	{Name: "VGETMANTPH", Summary: "Extract the normalised mantissas of packed FP16 values under an imm8 control",
		Bytes: []byte{0x62, 0x03, 0x04, 0x20, 0x26, 0xC0}, Form: ExtFormAmdVec2Imm, Mem: 2, Mask: true, Imm8: ExtImm8GetMant, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VGETMANTPH (EVEX.256.NP.0F3A.W0 26 /r /ib)"},
	{Name: "VGETMANTPH", Summary: "Extract the normalised mantissas of packed FP16 values under an imm8 control",
		Bytes: []byte{0x62, 0x03, 0x04, 0x00, 0x26, 0xC0}, Form: ExtFormAmdVec2Imm, Mem: 2, Mask: true, Imm8: ExtImm8GetMant, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VGETMANTPH (EVEX.128.NP.0F3A.W0 26 /r /ib)"},

	// AVX512-FP16 packed, the exponent and scale pair: the packed mirrors of
	// the scalar core's VGETEXPSH and VSCALEFSH, one vector of FP16 lanes
	// rather than the low scalar lane.  EVEX.NDS.MAP6.W0 in the 66 prefix
	// space the scalar pair shares, opcode 42 the exponent extract and 2C
	// the scale, three register lengths each.  The source of the extract
	// reads from memory full-width and with the broadcast factor beside it,
	// N the row's own element count; the second source of the scale reads
	// the same two shapes; every vector destination takes the the explicit K write
	// mask.  The embedded rounding the scalars carry belongs to no packed
	// spelling: the local GNU assembler refuses {sae} on both mnemonics
	// ("unknown vector operation", measured 2026-10-28), so neither row
	// declares the decoration; the mixed-class register pairings it refuses
	// ("register type mismatch") fall to the shared class gate alone.
	{Name: "VGETEXPPH", Summary: "Convert packed FP16 values to the unbiased exponents as FP16 values",
		Bytes: []byte{0x62, 0x06, 0x05, 0x40, 0x42, 0xC0}, Form: ExtFormAmdVec2, Mem: 1, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VGETEXPPH (EVEX.ND.512.66.MAP6.W0 42 /r)"},
	{Name: "VGETEXPPH", Summary: "Convert packed FP16 values to the unbiased exponents as FP16 values",
		Bytes: []byte{0x62, 0x06, 0x05, 0x20, 0x42, 0xC0}, Form: ExtFormAmdVec2, Mem: 1, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VGETEXPPH (EVEX.ND.256.66.MAP6.W0 42 /r)"},
	{Name: "VGETEXPPH", Summary: "Convert packed FP16 values to the unbiased exponents as FP16 values",
		Bytes: []byte{0x62, 0x06, 0x05, 0x00, 0x42, 0xC0}, Form: ExtFormAmdVec2, Mem: 1, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VGETEXPPH (EVEX.ND.128.66.MAP6.W0 42 /r)"},
	{Name: "VSCALEFPH", Summary: "Scale packed FP16 values by the integral ratio of a second vector",
		Bytes: []byte{0x62, 0x06, 0x05, 0x40, 0x2C, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VSCALEFPH (EVEX.NDS.512.66.MAP6.W0 2C /r)"},
	{Name: "VSCALEFPH", Summary: "Scale packed FP16 values by the integral ratio of a second vector",
		Bytes: []byte{0x62, 0x06, 0x05, 0x20, 0x2C, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VSCALEFPH (EVEX.NDS.256.66.MAP6.W0 2C /r)"},
	{Name: "VSCALEFPH", Summary: "Scale packed FP16 values by the integral ratio of a second vector",
		Bytes: []byte{0x62, 0x06, 0x05, 0x00, 0x2C, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VSCALEFPH (EVEX.NDS.128.66.MAP6.W0 2C /r)"},
	// The FP16 reciprocal and square-root estimates, 66.MAP6.W0 with opcode 4C
	// the reciprocal and 4E the square root, the prefix space the FP16 exponent
	// and scale share.  The source reads its full-width vector plain and with
	// the broadcast factor beside it, N the row's own element count (GNU as
	// 2.46.1 measured 2026-10-28 over the whole xmm/ymm/zmm factor grid: the
	// row's own factor lays the word, every other well-formed factor refuses
	// "unsupported broadcast for `vrcpph'", the twin of its BF16 mirrors'
	// verdicts).  The destination takes the the explicit K write mask.
	{Name: "VRCPPH", Summary: "Compute the reciprocal approximations of packed FP16 values",
		Bytes: []byte{0x62, 0x06, 0x05, 0x40, 0x4C, 0xC0}, Form: ExtFormAmdVec2, Mem: 1, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VRCPPH (EVEX.ND.512.66.MAP6.W0 4C /r)"},
	{Name: "VRCPPH", Summary: "Compute the reciprocal approximations of packed FP16 values",
		Bytes: []byte{0x62, 0x06, 0x05, 0x20, 0x4C, 0xC0}, Form: ExtFormAmdVec2, Mem: 1, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VRCPPH (EVEX.ND.256.66.MAP6.W0 4C /r)"},
	{Name: "VRCPPH", Summary: "Compute the reciprocal approximations of packed FP16 values",
		Bytes: []byte{0x62, 0x06, 0x05, 0x00, 0x4C, 0xC0}, Form: ExtFormAmdVec2, Mem: 1, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VRCPPH (EVEX.ND.128.66.MAP6.W0 4C /r)"},
	{Name: "VRSQRTPH", Summary: "Compute the reciprocal square root approximations of packed FP16 values",
		Bytes: []byte{0x62, 0x06, 0x05, 0x40, 0x4E, 0xC0}, Form: ExtFormAmdVec2, Mem: 1, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VRSQRTPH (EVEX.ND.512.66.MAP6.W0 4E /r)"},
	{Name: "VRSQRTPH", Summary: "Compute the reciprocal square root approximations of packed FP16 values",
		Bytes: []byte{0x62, 0x06, 0x05, 0x20, 0x4E, 0xC0}, Form: ExtFormAmdVec2, Mem: 1, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VRSQRTPH (EVEX.ND.256.66.MAP6.W0 4E /r)"},
	{Name: "VRSQRTPH", Summary: "Compute the reciprocal square root approximations of packed FP16 values",
		Bytes: []byte{0x62, 0x06, 0x05, 0x00, 0x4E, 0xC0}, Form: ExtFormAmdVec2, Mem: 1, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VRSQRTPH (EVEX.ND.128.66.MAP6.W0 4E /r)"},

	// AVX512-FP16 packed fused multiply-add: the twelve packed FMA
	// mnemonics of the FMA group, 132, 213 and 231 under the multiply-add,
	// multiply-subtract, add-subtract and subtract-add pairings, three
	// register widths each.  EVEX.NDS.66.MAP6.W0 throughout, the opcode low
	// byte the AVX512F single-precision FMA group carries one map over: 98
	// the add, 9A the subtract, 96 the add-subtract and 97 the
	// subtract-add, the 213 and 231 forms ten and twenty above.  The 512-bit
	// register forms take the embedded rounding, the VL forms none; the
	// destinations take the write mask and the memory shape of the second
	// source the broadcast factor.  The golden vectors are quoted from the
	// local GNU assembler, whose FP16 table matches the SDM entries row for
	// row; the add-subtract pairing adds on the odd lanes and subtracts on
	// the even ones, the subtract-add pairing the reverse.
	{Name: "VFMADD132PH", Summary: "Multiply packed FP16 values and add the product, the destination supplying a factor",
		Bytes: []byte{0x62, 0x06, 0x05, 0x40, 0x98, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Er: true, Bcast: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VFMADD132PH (EVEX.NDS.512.66.MAP6.W0 98 /r)"},
	{Name: "VFMADD132PH", Summary: "Multiply packed FP16 values and add the product, the destination supplying a factor",
		Bytes: []byte{0x62, 0x06, 0x05, 0x20, 0x98, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VFMADD132PH (EVEX.NDS.256.66.MAP6.W0 98 /r)"},
	{Name: "VFMADD132PH", Summary: "Multiply packed FP16 values and add the product, the destination supplying a factor",
		Bytes: []byte{0x62, 0x06, 0x05, 0x00, 0x98, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VFMADD132PH (EVEX.NDS.128.66.MAP6.W0 98 /r)"},
	{Name: "VFMADD213PH", Summary: "Multiply packed FP16 values and add the product, the destination supplying a factor and the added term",
		Bytes: []byte{0x62, 0x06, 0x05, 0x40, 0xA8, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Er: true, Bcast: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VFMADD213PH (EVEX.NDS.512.66.MAP6.W0 A8 /r)"},
	{Name: "VFMADD213PH", Summary: "Multiply packed FP16 values and add the product, the destination supplying a factor and the added term",
		Bytes: []byte{0x62, 0x06, 0x05, 0x20, 0xA8, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VFMADD213PH (EVEX.NDS.256.66.MAP6.W0 A8 /r)"},
	{Name: "VFMADD213PH", Summary: "Multiply packed FP16 values and add the product, the destination supplying a factor and the added term",
		Bytes: []byte{0x62, 0x06, 0x05, 0x00, 0xA8, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VFMADD213PH (EVEX.NDS.128.66.MAP6.W0 A8 /r)"},
	{Name: "VFMADD231PH", Summary: "Multiply packed FP16 values and add the product, the destination supplying the added term",
		Bytes: []byte{0x62, 0x06, 0x05, 0x40, 0xB8, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Er: true, Bcast: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VFMADD231PH (EVEX.NDS.512.66.MAP6.W0 B8 /r)"},
	{Name: "VFMADD231PH", Summary: "Multiply packed FP16 values and add the product, the destination supplying the added term",
		Bytes: []byte{0x62, 0x06, 0x05, 0x20, 0xB8, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VFMADD231PH (EVEX.NDS.256.66.MAP6.W0 B8 /r)"},
	{Name: "VFMADD231PH", Summary: "Multiply packed FP16 values and add the product, the destination supplying the added term",
		Bytes: []byte{0x62, 0x06, 0x05, 0x00, 0xB8, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VFMADD231PH (EVEX.NDS.128.66.MAP6.W0 B8 /r)"},
	{Name: "VFMSUB132PH", Summary: "Multiply packed FP16 values and subtract the product, the destination supplying a factor",
		Bytes: []byte{0x62, 0x06, 0x05, 0x40, 0x9A, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Er: true, Bcast: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VFMSUB132PH (EVEX.NDS.512.66.MAP6.W0 9A /r)"},
	{Name: "VFMSUB132PH", Summary: "Multiply packed FP16 values and subtract the product, the destination supplying a factor",
		Bytes: []byte{0x62, 0x06, 0x05, 0x20, 0x9A, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VFMSUB132PH (EVEX.NDS.256.66.MAP6.W0 9A /r)"},
	{Name: "VFMSUB132PH", Summary: "Multiply packed FP16 values and subtract the product, the destination supplying a factor",
		Bytes: []byte{0x62, 0x06, 0x05, 0x00, 0x9A, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VFMSUB132PH (EVEX.NDS.128.66.MAP6.W0 9A /r)"},
	{Name: "VFMSUB213PH", Summary: "Multiply packed FP16 values and subtract the product, the destination supplying a factor and the subtracted term",
		Bytes: []byte{0x62, 0x06, 0x05, 0x40, 0xAA, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Er: true, Bcast: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VFMSUB213PH (EVEX.NDS.512.66.MAP6.W0 AA /r)"},
	{Name: "VFMSUB213PH", Summary: "Multiply packed FP16 values and subtract the product, the destination supplying a factor and the subtracted term",
		Bytes: []byte{0x62, 0x06, 0x05, 0x20, 0xAA, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VFMSUB213PH (EVEX.NDS.256.66.MAP6.W0 AA /r)"},
	{Name: "VFMSUB213PH", Summary: "Multiply packed FP16 values and subtract the product, the destination supplying a factor and the subtracted term",
		Bytes: []byte{0x62, 0x06, 0x05, 0x00, 0xAA, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VFMSUB213PH (EVEX.NDS.128.66.MAP6.W0 AA /r)"},
	{Name: "VFMSUB231PH", Summary: "Multiply packed FP16 values and subtract the product, the destination supplying the subtracted term",
		Bytes: []byte{0x62, 0x06, 0x05, 0x40, 0xBA, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Er: true, Bcast: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VFMSUB231PH (EVEX.NDS.512.66.MAP6.W0 BA /r)"},
	{Name: "VFMSUB231PH", Summary: "Multiply packed FP16 values and subtract the product, the destination supplying the subtracted term",
		Bytes: []byte{0x62, 0x06, 0x05, 0x20, 0xBA, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VFMSUB231PH (EVEX.NDS.256.66.MAP6.W0 BA /r)"},
	{Name: "VFMSUB231PH", Summary: "Multiply packed FP16 values and subtract the product, the destination supplying the subtracted term",
		Bytes: []byte{0x62, 0x06, 0x05, 0x00, 0xBA, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VFMSUB231PH (EVEX.NDS.128.66.MAP6.W0 BA /r)"},
	{Name: "VFMADDSUB132PH", Summary: "Multiply packed FP16 values, adding the product on the odd lanes and subtracting it on the even ones, the destination supplying a factor",
		Bytes: []byte{0x62, 0x06, 0x05, 0x40, 0x96, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Er: true, Bcast: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VFMADDSUB132PH (EVEX.NDS.512.66.MAP6.W0 96 /r)"},
	{Name: "VFMADDSUB132PH", Summary: "Multiply packed FP16 values, adding the product on the odd lanes and subtracting it on the even ones, the destination supplying a factor",
		Bytes: []byte{0x62, 0x06, 0x05, 0x20, 0x96, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VFMADDSUB132PH (EVEX.NDS.256.66.MAP6.W0 96 /r)"},
	{Name: "VFMADDSUB132PH", Summary: "Multiply packed FP16 values, adding the product on the odd lanes and subtracting it on the even ones, the destination supplying a factor",
		Bytes: []byte{0x62, 0x06, 0x05, 0x00, 0x96, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VFMADDSUB132PH (EVEX.NDS.128.66.MAP6.W0 96 /r)"},
	{Name: "VFMADDSUB213PH", Summary: "Multiply packed FP16 values, adding the product on the odd lanes and subtracting it on the even ones, the destination supplying a factor and the added or subtracted term",
		Bytes: []byte{0x62, 0x06, 0x05, 0x40, 0xA6, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Er: true, Bcast: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VFMADDSUB213PH (EVEX.NDS.512.66.MAP6.W0 A6 /r)"},
	{Name: "VFMADDSUB213PH", Summary: "Multiply packed FP16 values, adding the product on the odd lanes and subtracting it on the even ones, the destination supplying a factor and the added or subtracted term",
		Bytes: []byte{0x62, 0x06, 0x05, 0x20, 0xA6, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VFMADDSUB213PH (EVEX.NDS.256.66.MAP6.W0 A6 /r)"},
	{Name: "VFMADDSUB213PH", Summary: "Multiply packed FP16 values, adding the product on the odd lanes and subtracting it on the even ones, the destination supplying a factor and the added or subtracted term",
		Bytes: []byte{0x62, 0x06, 0x05, 0x00, 0xA6, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VFMADDSUB213PH (EVEX.NDS.128.66.MAP6.W0 A6 /r)"},
	{Name: "VFMADDSUB231PH", Summary: "Multiply packed FP16 values, adding the product on the odd lanes and subtracting it on the even ones, the destination supplying the added or subtracted term",
		Bytes: []byte{0x62, 0x06, 0x05, 0x40, 0xB6, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Er: true, Bcast: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VFMADDSUB231PH (EVEX.NDS.512.66.MAP6.W0 B6 /r)"},
	{Name: "VFMADDSUB231PH", Summary: "Multiply packed FP16 values, adding the product on the odd lanes and subtracting it on the even ones, the destination supplying the added or subtracted term",
		Bytes: []byte{0x62, 0x06, 0x05, 0x20, 0xB6, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VFMADDSUB231PH (EVEX.NDS.256.66.MAP6.W0 B6 /r)"},
	{Name: "VFMADDSUB231PH", Summary: "Multiply packed FP16 values, adding the product on the odd lanes and subtracting it on the even ones, the destination supplying the added or subtracted term",
		Bytes: []byte{0x62, 0x06, 0x05, 0x00, 0xB6, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VFMADDSUB231PH (EVEX.NDS.128.66.MAP6.W0 B6 /r)"},
	{Name: "VFMSUBADD132PH", Summary: "Multiply packed FP16 values, subtracting the product on the odd lanes and adding it on the even ones, the destination supplying a factor",
		Bytes: []byte{0x62, 0x06, 0x05, 0x40, 0x97, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Er: true, Bcast: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VFMSUBADD132PH (EVEX.NDS.512.66.MAP6.W0 97 /r)"},
	{Name: "VFMSUBADD132PH", Summary: "Multiply packed FP16 values, subtracting the product on the odd lanes and adding it on the even ones, the destination supplying a factor",
		Bytes: []byte{0x62, 0x06, 0x05, 0x20, 0x97, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VFMSUBADD132PH (EVEX.NDS.256.66.MAP6.W0 97 /r)"},
	{Name: "VFMSUBADD132PH", Summary: "Multiply packed FP16 values, subtracting the product on the odd lanes and adding it on the even ones, the destination supplying a factor",
		Bytes: []byte{0x62, 0x06, 0x05, 0x00, 0x97, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VFMSUBADD132PH (EVEX.NDS.128.66.MAP6.W0 97 /r)"},
	{Name: "VFMSUBADD213PH", Summary: "Multiply packed FP16 values, subtracting the product on the odd lanes and adding it on the even ones, the destination supplying a factor and the added or subtracted term",
		Bytes: []byte{0x62, 0x06, 0x05, 0x40, 0xA7, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Er: true, Bcast: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VFMSUBADD213PH (EVEX.NDS.512.66.MAP6.W0 A7 /r)"},
	{Name: "VFMSUBADD213PH", Summary: "Multiply packed FP16 values, subtracting the product on the odd lanes and adding it on the even ones, the destination supplying a factor and the added or subtracted term",
		Bytes: []byte{0x62, 0x06, 0x05, 0x20, 0xA7, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VFMSUBADD213PH (EVEX.NDS.256.66.MAP6.W0 A7 /r)"},
	{Name: "VFMSUBADD213PH", Summary: "Multiply packed FP16 values, subtracting the product on the odd lanes and adding it on the even ones, the destination supplying a factor and the added or subtracted term",
		Bytes: []byte{0x62, 0x06, 0x05, 0x00, 0xA7, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VFMSUBADD213PH (EVEX.NDS.128.66.MAP6.W0 A7 /r)"},
	{Name: "VFMSUBADD231PH", Summary: "Multiply packed FP16 values, subtracting the product on the odd lanes and adding it on the even ones, the destination supplying the added or subtracted term",
		Bytes: []byte{0x62, 0x06, 0x05, 0x40, 0xB7, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Er: true, Bcast: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VFMSUBADD231PH (EVEX.NDS.512.66.MAP6.W0 B7 /r)"},
	{Name: "VFMSUBADD231PH", Summary: "Multiply packed FP16 values, subtracting the product on the odd lanes and adding it on the even ones, the destination supplying the added or subtracted term",
		Bytes: []byte{0x62, 0x06, 0x05, 0x20, 0xB7, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VFMSUBADD231PH (EVEX.NDS.256.66.MAP6.W0 B7 /r)"},
	{Name: "VFMSUBADD231PH", Summary: "Multiply packed FP16 values, subtracting the product on the odd lanes and adding it on the even ones, the destination supplying the added or subtracted term",
		Bytes: []byte{0x62, 0x06, 0x05, 0x00, 0xB7, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VFMSUBADD231PH (EVEX.NDS.128.66.MAP6.W0 B7 /r)"},

	// AVX512-FP16 scalar fused multiply-add: the scalar mirrors of the
	// packed FMA group, one half-precision value per lane, the 132, 213 and
	// 231 pairings of the multiply-add and the multiply-subtract.  The
	// scalar opcodes sit one above the packed ones, 99 the add and 9B the
	// subtract, in the LIG shape the rest of the scalar core carries.  The
	// destinations take the the explicit K write mask, the register forms the
	// embedded rounding, and the memory shape of the second source reads
	// its m16 plain.
	{Name: "VFMADD132SH", Summary: "Multiply scalar FP16 values and add the product, the destination supplying a factor",
		Bytes: []byte{0x62, 0x06, 0x05, 0x00, 0x99, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Er: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VFMADD132SH (EVEX.NDS.LIG.66.MAP6.W0 99 /r)"},
	{Name: "VFMADD213SH", Summary: "Multiply scalar FP16 values and add the product, the destination supplying a factor and the added term",
		Bytes: []byte{0x62, 0x06, 0x05, 0x00, 0xA9, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Er: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VFMADD213SH (EVEX.NDS.LIG.66.MAP6.W0 A9 /r)"},
	{Name: "VFMADD231SH", Summary: "Multiply scalar FP16 values and add the product, the destination supplying the added term",
		Bytes: []byte{0x62, 0x06, 0x05, 0x00, 0xB9, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Er: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VFMADD231SH (EVEX.NDS.LIG.66.MAP6.W0 B9 /r)"},
	{Name: "VFMSUB132SH", Summary: "Multiply scalar FP16 values and subtract the product, the destination supplying a factor",
		Bytes: []byte{0x62, 0x06, 0x05, 0x00, 0x9B, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Er: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VFMSUB132SH (EVEX.NDS.LIG.66.MAP6.W0 9B /r)"},
	{Name: "VFMSUB213SH", Summary: "Multiply scalar FP16 values and subtract the product, the destination supplying a factor and the subtracted term",
		Bytes: []byte{0x62, 0x06, 0x05, 0x00, 0xAB, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Er: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VFMSUB213SH (EVEX.NDS.LIG.66.MAP6.W0 AB /r)"},
	{Name: "VFMSUB231SH", Summary: "Multiply scalar FP16 values and subtract the product, the destination supplying the subtracted term",
		Bytes: []byte{0x62, 0x06, 0x05, 0x00, 0xBB, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Er: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VFMSUB231SH (EVEX.NDS.LIG.66.MAP6.W0 BB /r)"},

	// AVX512-FP16 complex multiply: the packed pair over the FP16 complex
	// pairs, F3 prefixing the multiply by the conjugate of the second
	// source and F2 the multiply of the conjugate of the first source, and
	// their scalar mirrors at D7.  A complex value needs both of its halves
	// beside one another, so the memory shape reads its full-width vector
	// plain and takes no broadcast, unlike the packed FMA; the 512-bit
	// register forms take the embedded rounding.  The scalar forms read
	// their m16 plain and take the the explicit K write mask and the rounding
	// beside it.
	{Name: "VFMULCPH", Summary: "Multiply packed complex FP16 values, conjugating the second source",
		Bytes: []byte{0x62, 0x06, 0x06, 0x40, 0xD6, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Er: true, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VFMULCPH (EVEX.NDS.512.F3.MAP6.W0 D6 /r)"},
	{Name: "VFMULCPH", Summary: "Multiply packed complex FP16 values, conjugating the second source",
		Bytes: []byte{0x62, 0x06, 0x06, 0x20, 0xD6, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VFMULCPH (EVEX.NDS.256.F3.MAP6.W0 D6 /r)"},
	{Name: "VFMULCPH", Summary: "Multiply packed complex FP16 values, conjugating the second source",
		Bytes: []byte{0x62, 0x06, 0x06, 0x00, 0xD6, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VFMULCPH (EVEX.NDS.128.F3.MAP6.W0 D6 /r)"},
	{Name: "VFCMULCPH", Summary: "Multiply packed complex FP16 values, conjugating the first source",
		Bytes: []byte{0x62, 0x06, 0x07, 0x40, 0xD6, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Er: true, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VFCMULCPH (EVEX.NDS.512.F2.MAP6.W0 D6 /r)"},
	{Name: "VFCMULCPH", Summary: "Multiply packed complex FP16 values, conjugating the first source",
		Bytes: []byte{0x62, 0x06, 0x07, 0x20, 0xD6, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VFCMULCPH (EVEX.NDS.256.F2.MAP6.W0 D6 /r)"},
	{Name: "VFCMULCPH", Summary: "Multiply packed complex FP16 values, conjugating the first source",
		Bytes: []byte{0x62, 0x06, 0x07, 0x00, 0xD6, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VFCMULCPH (EVEX.NDS.128.F2.MAP6.W0 D6 /r)"},
	{Name: "VFMULCSH", Summary: "Multiply scalar complex FP16 values, conjugating the second source",
		Bytes: []byte{0x62, 0x06, 0x06, 0x00, 0xD7, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Er: true, Elem: 4, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VFMULCSH (EVEX.NDS.LIG.F3.MAP6.W0 D7 /r)"},
	{Name: "VFCMULCSH", Summary: "Multiply scalar complex FP16 values, conjugating the first source",
		Bytes: []byte{0x62, 0x06, 0x07, 0x00, 0xD7, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Er: true, Elem: 4, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VFCMULCSH (EVEX.NDS.LIG.F2.MAP6.W0 D7 /r)"},

	// AVX512-FP16 complex fused multiply-add: the packed pair over the FP16
	// complex pairs, F3 prefixing the accumulate with the second source
	// conjugated and F2 the accumulate with the first source conjugated,
	// and their scalar mirrors at 57.  The word sums three complex values,
	// so the memory shape reads its full-width vector plain and takes no
	// broadcast, like the complex multiply above; the 512-bit register
	// forms take the embedded rounding and the scalar forms read their m16
	// plain with the the explicit K write mask and the rounding beside them.
	{Name: "VFMADDCPH", Summary: "Multiply-add packed complex FP16 values, conjugating the second source",
		Bytes: []byte{0x62, 0x06, 0x06, 0x40, 0x56, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Er: true, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VFMADDCPH (EVEX.NDS.512.F3.MAP6.W0 56 /r)"},
	{Name: "VFMADDCPH", Summary: "Multiply-add packed complex FP16 values, conjugating the second source",
		Bytes: []byte{0x62, 0x06, 0x06, 0x20, 0x56, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VFMADDCPH (EVEX.NDS.256.F3.MAP6.W0 56 /r)"},
	{Name: "VFMADDCPH", Summary: "Multiply-add packed complex FP16 values, conjugating the second source",
		Bytes: []byte{0x62, 0x06, 0x06, 0x00, 0x56, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VFMADDCPH (EVEX.NDS.128.F3.MAP6.W0 56 /r)"},
	{Name: "VFCMADDCPH", Summary: "Multiply-add packed complex FP16 values, conjugating the first source",
		Bytes: []byte{0x62, 0x06, 0x07, 0x40, 0x56, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Er: true, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VFCMADDCPH (EVEX.NDS.512.F2.MAP6.W0 56 /r)"},
	{Name: "VFCMADDCPH", Summary: "Multiply-add packed complex FP16 values, conjugating the first source",
		Bytes: []byte{0x62, 0x06, 0x07, 0x20, 0x56, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VFCMADDCPH (EVEX.NDS.256.F2.MAP6.W0 56 /r)"},
	{Name: "VFCMADDCPH", Summary: "Multiply-add packed complex FP16 values, conjugating the first source",
		Bytes: []byte{0x62, 0x06, 0x07, 0x00, 0x56, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VFCMADDCPH (EVEX.NDS.128.F2.MAP6.W0 56 /r)"},
	{Name: "VFMADDCSH", Summary: "Multiply-add scalar complex FP16 values, conjugating the second source",
		Bytes: []byte{0x62, 0x06, 0x06, 0x00, 0x57, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Er: true, Elem: 4, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VFMADDCSH (EVEX.NDS.LIG.F3.MAP6.W0 57 /r)"},
	{Name: "VFCMADDCSH", Summary: "Multiply-add scalar complex FP16 values, conjugating the first source",
		Bytes: []byte{0x62, 0x06, 0x07, 0x00, 0x57, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Er: true, Elem: 4, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VFCMADDCSH (EVEX.NDS.LIG.F2.MAP6.W0 57 /r)"},

	// AVX512-FP16 minimum or maximum: VMINMAXPH, the per-lane selection
	// under the imm8 control the AVX512DQ double- and single-precision pair
	// carries into the half-precision set, one control byte over the lanes.
	// EVEX.NDS.0F3A.W0 52 /r /ib, the control byte riding last as the
	// immediate operand it is.  The destinations take the write mask and the
	// memory shape of the second source reads its full-width vector plain.
	{Name: "VMINMAXPH", Summary: "Return the per-lane minimum or maximum of packed FP16 values under an imm8 control",
		Bytes: []byte{0x62, 0x03, 0x04, 0x40, 0x52, 0xC0}, Form: ExtFormAmdVec3Imm, Mem: 3, Mask: true, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VMINMAXPH (EVEX.NDS.512.0F3A.W0 52 /r /ib)"},
	{Name: "VMINMAXPH", Summary: "Return the per-lane minimum or maximum of packed FP16 values under an imm8 control",
		Bytes: []byte{0x62, 0x03, 0x04, 0x20, 0x52, 0xC0}, Form: ExtFormAmdVec3Imm, Mem: 3, Mask: true, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VMINMAXPH (EVEX.NDS.256.0F3A.W0 52 /r /ib)"},
	{Name: "VMINMAXPH", Summary: "Return the per-lane minimum or maximum of packed FP16 values under an imm8 control",
		Bytes: []byte{0x62, 0x03, 0x04, 0x00, 0x52, 0xC0}, Form: ExtFormAmdVec3Imm, Mem: 3, Mask: true, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VMINMAXPH (EVEX.NDS.128.0F3A.W0 52 /r /ib)"},

	// The scalar mirror: VMINMAXSH picks between one pair of FP16 values
	// under the same imm8 control, EVEX.NDS.LIG.0F3A.W0 53 /r /ib, the
	// control byte riding last as the packed form's does.  The destination
	// takes the the explicit K write mask the AVX10.2 specification spells and its
	// pseudocode zeroes under, the local GNU assembler encoding the same
	// word; the m16 memory source takes no broadcast.
	{Name: "VMINMAXSH", Summary: "Return the minimum or maximum of scalar FP16 values under an imm8 control",
		Bytes: []byte{0x62, 0x03, 0x04, 0x00, 0x53, 0xC0}, Form: ExtFormAmdVec3Imm, Mem: 3, Mask: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VMINMAXSH (EVEX.NDS.LIG.0F3A.W0 53 /r /ib)"},

	// The AVX10.2 min/max beside the FP16 pair: VMINMAXPS and VMINMAXPD,
	// the single- and double-precision packed selections under the same imm8
	// control VMINMAXPH carries, and their scalar mirrors VMINMAXSS and
	// VMINMAXSD.  EVEX.NDS.0F3A 52 /r /ib packed and 53 /r /ib scalar, W0
	// the single-precision pair and W1 the double-precision one, three
	// register lengths on the packed forms and LIG on the scalar ones.  The
	// packed memory sources take the broadcast factor beside the full-width
	// vector, the element a dword for PS and a qword for PD, the scalar m32
	// and m64 read plain; every destination takes the the explicit K write mask,
	// and none takes a rounding control, the manual spelling no .SAE for
	// the family and the local GNU assembler refusing the decoration.  Every
	// row is quoted from the local GNU assembler (2.46) byte for byte.
	{Name: "VMINMAXPS", Summary: "Return the per-lane minimum or maximum of packed single-precision values under an imm8 control",
		Bytes: []byte{0x62, 0x03, 0x05, 0x40, 0x52, 0xC0}, Form: ExtFormAmdVec3Imm, Mem: 3, Mask: true, Bcast: true, Elem: 4, Feature: ExtFeatureAVX102,
		Ref: "Intel SDM Vol. 2C, VMINMAXPS (EVEX.NDS.512.66.0F3A.W0 52 /r /ib)"},
	{Name: "VMINMAXPS", Summary: "Return the per-lane minimum or maximum of packed single-precision values under an imm8 control",
		Bytes: []byte{0x62, 0x03, 0x05, 0x20, 0x52, 0xC0}, Form: ExtFormAmdVec3Imm, Mem: 3, Mask: true, Bcast: true, Elem: 4, Feature: ExtFeatureAVX102,
		Ref: "Intel SDM Vol. 2C, VMINMAXPS (EVEX.NDS.256.66.0F3A.W0 52 /r /ib)"},
	{Name: "VMINMAXPS", Summary: "Return the per-lane minimum or maximum of packed single-precision values under an imm8 control",
		Bytes: []byte{0x62, 0x03, 0x05, 0x00, 0x52, 0xC0}, Form: ExtFormAmdVec3Imm, Mem: 3, Mask: true, Bcast: true, Elem: 4, Feature: ExtFeatureAVX102,
		Ref: "Intel SDM Vol. 2C, VMINMAXPS (EVEX.NDS.128.66.0F3A.W0 52 /r /ib)"},
	{Name: "VMINMAXPD", Summary: "Return the per-lane minimum or maximum of packed double-precision values under an imm8 control",
		Bytes: []byte{0x62, 0x03, 0x85, 0x40, 0x52, 0xC0}, Form: ExtFormAmdVec3Imm, Mem: 3, Mask: true, Bcast: true, Elem: 8, Feature: ExtFeatureAVX102,
		Ref: "Intel SDM Vol. 2C, VMINMAXPD (EVEX.NDS.512.66.0F3A.W1 52 /r /ib)"},
	{Name: "VMINMAXPD", Summary: "Return the per-lane minimum or maximum of packed double-precision values under an imm8 control",
		Bytes: []byte{0x62, 0x03, 0x85, 0x20, 0x52, 0xC0}, Form: ExtFormAmdVec3Imm, Mem: 3, Mask: true, Bcast: true, Elem: 8, Feature: ExtFeatureAVX102,
		Ref: "Intel SDM Vol. 2C, VMINMAXPD (EVEX.NDS.256.66.0F3A.W1 52 /r /ib)"},
	{Name: "VMINMAXPD", Summary: "Return the per-lane minimum or maximum of packed double-precision values under an imm8 control",
		Bytes: []byte{0x62, 0x03, 0x85, 0x00, 0x52, 0xC0}, Form: ExtFormAmdVec3Imm, Mem: 3, Mask: true, Bcast: true, Elem: 8, Feature: ExtFeatureAVX102,
		Ref: "Intel SDM Vol. 2C, VMINMAXPD (EVEX.NDS.128.66.0F3A.W1 52 /r /ib)"},
	{Name: "VMINMAXSS", Summary: "Return the minimum or maximum of scalar single-precision values under an imm8 control",
		Bytes: []byte{0x62, 0x03, 0x05, 0x00, 0x53, 0xC0}, Form: ExtFormAmdVec3Imm, Mem: 3, Mask: true, Elem: 4, Feature: ExtFeatureAVX102,
		Ref: "Intel SDM Vol. 2C, VMINMAXSS (EVEX.NDS.LIG.66.0F3A.W0 53 /r /ib)"},
	{Name: "VMINMAXSD", Summary: "Return the minimum or maximum of scalar double-precision values under an imm8 control",
		Bytes: []byte{0x62, 0x03, 0x85, 0x00, 0x53, 0xC0}, Form: ExtFormAmdVec3Imm, Mem: 3, Mask: true, Elem: 8, Feature: ExtFeatureAVX102,
		Ref: "Intel SDM Vol. 2C, VMINMAXSD (EVEX.NDS.LIG.66.0F3A.W1 53 /r /ib)"},

	// The AVX10.2 BF16 mirror of the min/max family: VMINMAXBF16, the same
	// per-lane selection under the imm8 control over packed BF16 lanes,
	// EVEX.NDS.F2.0F3A.W0 52 /r /ib, the F2 prefix space the BF16 converts
	// share, the second source reading its full-width vector plain and with
	// the broadcast factor beside it, the destinations write-masked.  Every
	// word below is the local GNU assembler's own, measured 2026-10-28.
	{Name: "VMINMAXBF16", Summary: "Return the per-lane minimum or maximum of packed BF16 values under an imm8 control",
		Bytes: []byte{0x62, 0x03, 0x07, 0x40, 0x52, 0xC0}, Form: ExtFormAmdVec3Imm, Mem: 3, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel AVX10.2 Specification 361050, VMINMAXBF16 (EVEX.NDS.512.F2.0F3A.W0 52 /r /ib)"},
	{Name: "VMINMAXBF16", Summary: "Return the per-lane minimum or maximum of packed BF16 values under an imm8 control",
		Bytes: []byte{0x62, 0x03, 0x07, 0x20, 0x52, 0xC0}, Form: ExtFormAmdVec3Imm, Mem: 3, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel AVX10.2 Specification 361050, VMINMAXBF16 (EVEX.NDS.256.F2.0F3A.W0 52 /r /ib)"},
	{Name: "VMINMAXBF16", Summary: "Return the per-lane minimum or maximum of packed BF16 values under an imm8 control",
		Bytes: []byte{0x62, 0x03, 0x07, 0x00, 0x52, 0xC0}, Form: ExtFormAmdVec3Imm, Mem: 3, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel AVX10.2 Specification 361050, VMINMAXBF16 (EVEX.NDS.128.F2.0F3A.W0 52 /r /ib)"},
	// The AVX10.2 BF16 packed arithmetic mirrors: the six operations the FP16
	// core carries one prefix space over, on 66.MAP5.W0 with opcodes 58 the
	// sum, 5C the difference, 59 the product, 5E the quotient, 5D the minimum
	// and 5F the maximum, three register lengths each.  The second source reads
	// its full-width vector plain and with the broadcast factor beside it, and
	// every destination takes the the explicit K write mask; the layer spells no
	// rounding control with any of these ten words.  The go tool has never
	// known any of them (measured 2026-10-28, "unrecognized instruction" on all
	// ten: the six rows here and the four approximations beside them).  Every
	// row is quoted from the local GNU assembler (2.46.1) byte for byte.
	{Name: "VADDBF16", Summary: "Compute the sums of packed BF16 values",
		Bytes: []byte{0x62, 0x05, 0x05, 0x40, 0x58, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel AVX10.2 Specification 361050, VADDBF16 (EVEX.NDS.512.66.MAP5.W0 58 /r)"},
	{Name: "VADDBF16", Summary: "Compute the sums of packed BF16 values",
		Bytes: []byte{0x62, 0x05, 0x05, 0x20, 0x58, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel AVX10.2 Specification 361050, VADDBF16 (EVEX.NDS.256.66.MAP5.W0 58 /r)"},
	{Name: "VADDBF16", Summary: "Compute the sums of packed BF16 values",
		Bytes: []byte{0x62, 0x05, 0x05, 0x00, 0x58, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel AVX10.2 Specification 361050, VADDBF16 (EVEX.NDS.128.66.MAP5.W0 58 /r)"},
	{Name: "VSUBBF16", Summary: "Compute the differences of packed BF16 values",
		Bytes: []byte{0x62, 0x05, 0x05, 0x40, 0x5C, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel AVX10.2 Specification 361050, VSUBBF16 (EVEX.NDS.512.66.MAP5.W0 5C /r)"},
	{Name: "VSUBBF16", Summary: "Compute the differences of packed BF16 values",
		Bytes: []byte{0x62, 0x05, 0x05, 0x20, 0x5C, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel AVX10.2 Specification 361050, VSUBBF16 (EVEX.NDS.256.66.MAP5.W0 5C /r)"},
	{Name: "VSUBBF16", Summary: "Compute the differences of packed BF16 values",
		Bytes: []byte{0x62, 0x05, 0x05, 0x00, 0x5C, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel AVX10.2 Specification 361050, VSUBBF16 (EVEX.NDS.128.66.MAP5.W0 5C /r)"},
	{Name: "VMULBF16", Summary: "Compute the products of packed BF16 values",
		Bytes: []byte{0x62, 0x05, 0x05, 0x40, 0x59, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel AVX10.2 Specification 361050, VMULBF16 (EVEX.NDS.512.66.MAP5.W0 59 /r)"},
	{Name: "VMULBF16", Summary: "Compute the products of packed BF16 values",
		Bytes: []byte{0x62, 0x05, 0x05, 0x20, 0x59, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel AVX10.2 Specification 361050, VMULBF16 (EVEX.NDS.256.66.MAP5.W0 59 /r)"},
	{Name: "VMULBF16", Summary: "Compute the products of packed BF16 values",
		Bytes: []byte{0x62, 0x05, 0x05, 0x00, 0x59, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel AVX10.2 Specification 361050, VMULBF16 (EVEX.NDS.128.66.MAP5.W0 59 /r)"},
	{Name: "VDIVBF16", Summary: "Compute the quotients of packed BF16 values",
		Bytes: []byte{0x62, 0x05, 0x05, 0x40, 0x5E, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel AVX10.2 Specification 361050, VDIVBF16 (EVEX.NDS.512.66.MAP5.W0 5E /r)"},
	{Name: "VDIVBF16", Summary: "Compute the quotients of packed BF16 values",
		Bytes: []byte{0x62, 0x05, 0x05, 0x20, 0x5E, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel AVX10.2 Specification 361050, VDIVBF16 (EVEX.NDS.256.66.MAP5.W0 5E /r)"},
	{Name: "VDIVBF16", Summary: "Compute the quotients of packed BF16 values",
		Bytes: []byte{0x62, 0x05, 0x05, 0x00, 0x5E, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel AVX10.2 Specification 361050, VDIVBF16 (EVEX.NDS.128.66.MAP5.W0 5E /r)"},
	{Name: "VMINBF16", Summary: "Return the packed BF16 minima of pairs of values",
		Bytes: []byte{0x62, 0x05, 0x05, 0x40, 0x5D, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel AVX10.2 Specification 361050, VMINBF16 (EVEX.NDS.512.66.MAP5.W0 5D /r)"},
	{Name: "VMINBF16", Summary: "Return the packed BF16 minima of pairs of values",
		Bytes: []byte{0x62, 0x05, 0x05, 0x20, 0x5D, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel AVX10.2 Specification 361050, VMINBF16 (EVEX.NDS.256.66.MAP5.W0 5D /r)"},
	{Name: "VMINBF16", Summary: "Return the packed BF16 minima of pairs of values",
		Bytes: []byte{0x62, 0x05, 0x05, 0x00, 0x5D, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel AVX10.2 Specification 361050, VMINBF16 (EVEX.NDS.128.66.MAP5.W0 5D /r)"},
	{Name: "VMAXBF16", Summary: "Return the packed BF16 maxima of pairs of values",
		Bytes: []byte{0x62, 0x05, 0x05, 0x40, 0x5F, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel AVX10.2 Specification 361050, VMAXBF16 (EVEX.NDS.512.66.MAP5.W0 5F /r)"},
	{Name: "VMAXBF16", Summary: "Return the packed BF16 maxima of pairs of values",
		Bytes: []byte{0x62, 0x05, 0x05, 0x20, 0x5F, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel AVX10.2 Specification 361050, VMAXBF16 (EVEX.NDS.256.66.MAP5.W0 5F /r)"},
	{Name: "VMAXBF16", Summary: "Return the packed BF16 maxima of pairs of values",
		Bytes: []byte{0x62, 0x05, 0x05, 0x00, 0x5F, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel AVX10.2 Specification 361050, VMAXBF16 (EVEX.NDS.128.66.MAP5.W0 5F /r)"},

	// The AVX10.2 FP8 conversions, the OCP 8-bit floating-point formats BF8
	// (E5M2) and HF8 (E4M3) against the FP16 lanes: the four narrowing
	// converts, truncated under the plain mnemonics and saturating under the
	// S ones, the widening HF8 convert (no BF8 widening exists, the format
	// has no instruction back), the joint two-source converts that scale
	// each pair by its maximum exponent, and the bias converts that add the
	// third source beneath the mantissa before the truncation.  Every memory
	// position but the widening convert's carries the broadcast factor of
	// its single FP16 element as EVEX.b, the verdict GNU as 2.46.1 measures
	// over the family at every destination width: the narrowing converts'
	// memory source broadcasts .8, .16 and .32 by length (the
	// well-formed factors between refuse, "unsupported broadcast", as do
	// {1to0}, {1to1} and {1to64} outright), the joint and bias converts
	// broadcast their second source by the same counts, and the widening
	// convert takes no broadcast at all, its m64, m128 and m256 sources
	// reading plain.  The narrowing converts hold a half-width destination
	// at every length; the widening convert holds a half-width source; the
	// joint converts keep the full width on all three operands; the bias
	// converts narrow the destination against full-width sources, the
	// half-width three-vector shape L'L names by its sources.  Every
	// destination takes the the explicit K write mask, none takes a rounding
	// control, the conversions raising no floating-point exception, and
	// every row is quoted from the local GNU assembler (2.46) byte for byte.
	{Name: "VCVTPH2BF8", Summary: "Convert packed FP16 values to packed BF8 values, truncated, half-width destination",
		Bytes: []byte{0x62, 0x02, 0x06, 0x40, 0x74, 0xC0}, Form: ExtFormAmdVec2Half, Mem: 1, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel SDM Vol. 2C, VCVTPH2BF8 (EVEX.512.F3.0F38.W0 74 /r, YMM destination, m512/m16bcst source)"},
	{Name: "VCVTPH2BF8", Summary: "Convert packed FP16 values to packed BF8 values, truncated, half-width destination",
		Bytes: []byte{0x62, 0x02, 0x06, 0x20, 0x74, 0xC0}, Form: ExtFormAmdVec2Half, Mem: 1, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel SDM Vol. 2C, VCVTPH2BF8 (EVEX.256.F3.0F38.W0 74 /r, XMM destination, m256/m16bcst source)"},
	{Name: "VCVTPH2BF8", Summary: "Convert packed FP16 values to packed BF8 values, truncated, half-width destination",
		Bytes: []byte{0x62, 0x02, 0x06, 0x00, 0x74, 0xC0}, Form: ExtFormAmdVec2Half, Mem: 1, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel SDM Vol. 2C, VCVTPH2BF8 (EVEX.128.F3.0F38.W0 74 /r, XMM destination, m128/m16bcst source)"},
	{Name: "VCVTPH2BF8X", Summary: "Convert packed FP16 values to packed BF8 values, truncated, the 128-bit memory source",
		Bytes: []byte{0x62, 0x02, 0x06, 0x00, 0x74, 0xC0}, Form: ExtFormAmdVec2Half, Mem: 1, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel SDM Vol. 2C, VCVTPH2BF8 (EVEX.128.F3.0F38.W0 74 /r, m128 source, the length-suffixed spelling)"},
	{Name: "VCVTPH2BF8Y", Summary: "Convert packed FP16 values to packed BF8 values, truncated, the 256-bit memory source",
		Bytes: []byte{0x62, 0x02, 0x06, 0x20, 0x74, 0xC0}, Form: ExtFormAmdVec2Half, Mem: 1, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel SDM Vol. 2C, VCVTPH2BF8 (EVEX.256.F3.0F38.W0 74 /r, m256 source, the length-suffixed spelling)"},
	{Name: "VCVTPH2BF8S", Summary: "Convert packed FP16 values to packed BF8 values, saturating, half-width destination",
		Bytes: []byte{0x62, 0x05, 0x06, 0x40, 0x74, 0xC0}, Form: ExtFormAmdVec2Half, Mem: 1, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel SDM Vol. 2C, VCVTPH2BF8S (EVEX.512.F3.MAP5.W0 74 /r, YMM destination, m512/m16bcst source)"},
	{Name: "VCVTPH2BF8S", Summary: "Convert packed FP16 values to packed BF8 values, saturating, half-width destination",
		Bytes: []byte{0x62, 0x05, 0x06, 0x20, 0x74, 0xC0}, Form: ExtFormAmdVec2Half, Mem: 1, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel SDM Vol. 2C, VCVTPH2BF8S (EVEX.256.F3.MAP5.W0 74 /r, XMM destination, m256/m16bcst source)"},
	{Name: "VCVTPH2BF8S", Summary: "Convert packed FP16 values to packed BF8 values, saturating, half-width destination",
		Bytes: []byte{0x62, 0x05, 0x06, 0x00, 0x74, 0xC0}, Form: ExtFormAmdVec2Half, Mem: 1, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel SDM Vol. 2C, VCVTPH2BF8S (EVEX.128.F3.MAP5.W0 74 /r, XMM destination, m128/m16bcst source)"},
	{Name: "VCVTPH2BF8SX", Summary: "Convert packed FP16 values to packed BF8 values, saturating, the 128-bit memory source",
		Bytes: []byte{0x62, 0x05, 0x06, 0x00, 0x74, 0xC0}, Form: ExtFormAmdVec2Half, Mem: 1, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel SDM Vol. 2C, VCVTPH2BF8S (EVEX.128.F3.MAP5.W0 74 /r, m128 source, the length-suffixed spelling)"},
	{Name: "VCVTPH2BF8SY", Summary: "Convert packed FP16 values to packed BF8 values, saturating, the 256-bit memory source",
		Bytes: []byte{0x62, 0x05, 0x06, 0x20, 0x74, 0xC0}, Form: ExtFormAmdVec2Half, Mem: 1, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel SDM Vol. 2C, VCVTPH2BF8S (EVEX.256.F3.MAP5.W0 74 /r, m256 source, the length-suffixed spelling)"},
	{Name: "VCVTPH2HF8", Summary: "Convert packed FP16 values to packed HF8 values, truncated, half-width destination",
		Bytes: []byte{0x62, 0x05, 0x06, 0x40, 0x18, 0xC0}, Form: ExtFormAmdVec2Half, Mem: 1, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel SDM Vol. 2C, VCVTPH2HF8 (EVEX.512.F3.MAP5.W0 18 /r, YMM destination, m512/m16bcst source)"},
	{Name: "VCVTPH2HF8", Summary: "Convert packed FP16 values to packed HF8 values, truncated, half-width destination",
		Bytes: []byte{0x62, 0x05, 0x06, 0x20, 0x18, 0xC0}, Form: ExtFormAmdVec2Half, Mem: 1, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel SDM Vol. 2C, VCVTPH2HF8 (EVEX.256.F3.MAP5.W0 18 /r, XMM destination, m256/m16bcst source)"},
	{Name: "VCVTPH2HF8", Summary: "Convert packed FP16 values to packed HF8 values, truncated, half-width destination",
		Bytes: []byte{0x62, 0x05, 0x06, 0x00, 0x18, 0xC0}, Form: ExtFormAmdVec2Half, Mem: 1, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel SDM Vol. 2C, VCVTPH2HF8 (EVEX.128.F3.MAP5.W0 18 /r, XMM destination, m128/m16bcst source)"},
	{Name: "VCVTPH2HF8X", Summary: "Convert packed FP16 values to packed HF8 values, truncated, the 128-bit memory source",
		Bytes: []byte{0x62, 0x05, 0x06, 0x00, 0x18, 0xC0}, Form: ExtFormAmdVec2Half, Mem: 1, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel SDM Vol. 2C, VCVTPH2HF8 (EVEX.128.F3.MAP5.W0 18 /r, m128 source, the length-suffixed spelling)"},
	{Name: "VCVTPH2HF8Y", Summary: "Convert packed FP16 values to packed HF8 values, truncated, the 256-bit memory source",
		Bytes: []byte{0x62, 0x05, 0x06, 0x20, 0x18, 0xC0}, Form: ExtFormAmdVec2Half, Mem: 1, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel SDM Vol. 2C, VCVTPH2HF8 (EVEX.256.F3.MAP5.W0 18 /r, m256 source, the length-suffixed spelling)"},
	{Name: "VCVTPH2HF8S", Summary: "Convert packed FP16 values to packed HF8 values, saturating, half-width destination",
		Bytes: []byte{0x62, 0x05, 0x06, 0x40, 0x1B, 0xC0}, Form: ExtFormAmdVec2Half, Mem: 1, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel SDM Vol. 2C, VCVTPH2HF8S (EVEX.512.F3.MAP5.W0 1B /r, YMM destination, m512/m16bcst source)"},
	{Name: "VCVTPH2HF8S", Summary: "Convert packed FP16 values to packed HF8 values, saturating, half-width destination",
		Bytes: []byte{0x62, 0x05, 0x06, 0x20, 0x1B, 0xC0}, Form: ExtFormAmdVec2Half, Mem: 1, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel SDM Vol. 2C, VCVTPH2HF8S (EVEX.256.F3.MAP5.W0 1B /r, XMM destination, m256/m16bcst source)"},
	{Name: "VCVTPH2HF8S", Summary: "Convert packed FP16 values to packed HF8 values, saturating, half-width destination",
		Bytes: []byte{0x62, 0x05, 0x06, 0x00, 0x1B, 0xC0}, Form: ExtFormAmdVec2Half, Mem: 1, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel SDM Vol. 2C, VCVTPH2HF8S (EVEX.128.F3.MAP5.W0 1B /r, XMM destination, m128/m16bcst source)"},
	{Name: "VCVTPH2HF8SX", Summary: "Convert packed FP16 values to packed HF8 values, saturating, the 128-bit memory source",
		Bytes: []byte{0x62, 0x05, 0x06, 0x00, 0x1B, 0xC0}, Form: ExtFormAmdVec2Half, Mem: 1, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel SDM Vol. 2C, VCVTPH2HF8S (EVEX.128.F3.MAP5.W0 1B /r, m128 source, the length-suffixed spelling)"},
	{Name: "VCVTPH2HF8SY", Summary: "Convert packed FP16 values to packed HF8 values, saturating, the 256-bit memory source",
		Bytes: []byte{0x62, 0x05, 0x06, 0x20, 0x1B, 0xC0}, Form: ExtFormAmdVec2Half, Mem: 1, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel SDM Vol. 2C, VCVTPH2HF8S (EVEX.256.F3.MAP5.W0 1B /r, m256 source, the length-suffixed spelling)"},
	{Name: "VCVTHF82PH", Summary: "Convert packed HF8 values to packed FP16 values, widened, half-width source",
		Bytes: []byte{0x62, 0x05, 0x07, 0x40, 0x1E, 0xC0}, Form: ExtFormAmdVec2Wide, Mem: 1, Mask: true, Feature: ExtFeatureAVX102,
		Ref: "Intel SDM Vol. 2C, VCVTHF82PH (EVEX.512.F2.MAP5.W0 1E /r, YMM source)"},
	{Name: "VCVTHF82PH", Summary: "Convert packed HF8 values to packed FP16 values, widened, half-width source",
		Bytes: []byte{0x62, 0x05, 0x07, 0x20, 0x1E, 0xC0}, Form: ExtFormAmdVec2Wide, Mem: 1, Mask: true, Feature: ExtFeatureAVX102,
		Ref: "Intel SDM Vol. 2C, VCVTHF82PH (EVEX.256.F2.MAP5.W0 1E /r, XMM source)"},
	{Name: "VCVTHF82PH", Summary: "Convert packed HF8 values to packed FP16 values, widened, half-width source",
		Bytes: []byte{0x62, 0x05, 0x07, 0x00, 0x1E, 0xC0}, Form: ExtFormAmdVec2Wide, Mem: 1, Mask: true, Feature: ExtFeatureAVX102,
		Ref: "Intel SDM Vol. 2C, VCVTHF82PH (EVEX.128.F2.MAP5.W0 1E /r, XMM source)"},
	{Name: "VCVT2PH2BF8", Summary: "Convert two packed FP16 vectors to packed BF8 values under the pairwise maximum exponent, truncated",
		Bytes: []byte{0x62, 0x02, 0x07, 0x40, 0x74, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel SDM Vol. 2C, VCVT2PH2BF8 (EVEX.NDS.512.F2.0F38.W0 74 /r, m512/m16bcst source)"},
	{Name: "VCVT2PH2BF8", Summary: "Convert two packed FP16 vectors to packed BF8 values under the pairwise maximum exponent, truncated",
		Bytes: []byte{0x62, 0x02, 0x07, 0x20, 0x74, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel SDM Vol. 2C, VCVT2PH2BF8 (EVEX.NDS.256.F2.0F38.W0 74 /r, m256/m16bcst source)"},
	{Name: "VCVT2PH2BF8", Summary: "Convert two packed FP16 vectors to packed BF8 values under the pairwise maximum exponent, truncated",
		Bytes: []byte{0x62, 0x02, 0x07, 0x00, 0x74, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel SDM Vol. 2C, VCVT2PH2BF8 (EVEX.NDS.128.F2.0F38.W0 74 /r, m128/m16bcst source)"},
	{Name: "VCVT2PH2BF8S", Summary: "Convert two packed FP16 vectors to packed BF8 values under the pairwise maximum exponent, saturating",
		Bytes: []byte{0x62, 0x05, 0x07, 0x40, 0x74, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel SDM Vol. 2C, VCVT2PH2BF8S (EVEX.NDS.512.F2.MAP5.W0 74 /r, m512/m16bcst source)"},
	{Name: "VCVT2PH2BF8S", Summary: "Convert two packed FP16 vectors to packed BF8 values under the pairwise maximum exponent, saturating",
		Bytes: []byte{0x62, 0x05, 0x07, 0x20, 0x74, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel SDM Vol. 2C, VCVT2PH2BF8S (EVEX.NDS.256.F2.MAP5.W0 74 /r, m256/m16bcst source)"},
	{Name: "VCVT2PH2BF8S", Summary: "Convert two packed FP16 vectors to packed BF8 values under the pairwise maximum exponent, saturating",
		Bytes: []byte{0x62, 0x05, 0x07, 0x00, 0x74, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel SDM Vol. 2C, VCVT2PH2BF8S (EVEX.NDS.128.F2.MAP5.W0 74 /r, m128/m16bcst source)"},
	{Name: "VCVT2PH2HF8", Summary: "Convert two packed FP16 vectors to packed HF8 values under the pairwise maximum exponent, truncated",
		Bytes: []byte{0x62, 0x05, 0x07, 0x40, 0x18, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel SDM Vol. 2C, VCVT2PH2HF8 (EVEX.NDS.512.F2.MAP5.W0 18 /r, m512/m16bcst source)"},
	{Name: "VCVT2PH2HF8", Summary: "Convert two packed FP16 vectors to packed HF8 values under the pairwise maximum exponent, truncated",
		Bytes: []byte{0x62, 0x05, 0x07, 0x20, 0x18, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel SDM Vol. 2C, VCVT2PH2HF8 (EVEX.NDS.256.F2.MAP5.W0 18 /r, m256/m16bcst source)"},
	{Name: "VCVT2PH2HF8", Summary: "Convert two packed FP16 vectors to packed HF8 values under the pairwise maximum exponent, truncated",
		Bytes: []byte{0x62, 0x05, 0x07, 0x00, 0x18, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel SDM Vol. 2C, VCVT2PH2HF8 (EVEX.NDS.128.F2.MAP5.W0 18 /r, m128/m16bcst source)"},
	{Name: "VCVT2PH2HF8S", Summary: "Convert two packed FP16 vectors to packed HF8 values under the pairwise maximum exponent, saturating",
		Bytes: []byte{0x62, 0x05, 0x07, 0x40, 0x1B, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel SDM Vol. 2C, VCVT2PH2HF8S (EVEX.NDS.512.F2.MAP5.W0 1B /r, m512/m16bcst source)"},
	{Name: "VCVT2PH2HF8S", Summary: "Convert two packed FP16 vectors to packed HF8 values under the pairwise maximum exponent, saturating",
		Bytes: []byte{0x62, 0x05, 0x07, 0x20, 0x1B, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel SDM Vol. 2C, VCVT2PH2HF8S (EVEX.NDS.256.F2.MAP5.W0 1B /r, m256/m16bcst source)"},
	{Name: "VCVT2PH2HF8S", Summary: "Convert two packed FP16 vectors to packed HF8 values under the pairwise maximum exponent, saturating",
		Bytes: []byte{0x62, 0x05, 0x07, 0x00, 0x1B, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel SDM Vol. 2C, VCVT2PH2HF8S (EVEX.NDS.128.F2.MAP5.W0 1B /r, m128/m16bcst source)"},
	{Name: "VCVTBIASPH2BF8", Summary: "Convert packed FP16 values plus a packed FP16 bias to packed BF8 values, truncated, half-width destination",
		Bytes: []byte{0x62, 0x02, 0x04, 0x40, 0x74, 0xC0}, Form: ExtFormAmdVec3Half, Mem: 2, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel SDM Vol. 2C, VCVTBIASPH2BF8 (EVEX.NDS.512.NP.0F38.W0 74 /r, YMM destination, m512/m16bcst source)"},
	{Name: "VCVTBIASPH2BF8", Summary: "Convert packed FP16 values plus a packed FP16 bias to packed BF8 values, truncated, half-width destination",
		Bytes: []byte{0x62, 0x02, 0x04, 0x20, 0x74, 0xC0}, Form: ExtFormAmdVec3Half, Mem: 2, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel SDM Vol. 2C, VCVTBIASPH2BF8 (EVEX.NDS.256.NP.0F38.W0 74 /r, XMM destination, m256/m16bcst source)"},
	{Name: "VCVTBIASPH2BF8", Summary: "Convert packed FP16 values plus a packed FP16 bias to packed BF8 values, truncated, half-width destination",
		Bytes: []byte{0x62, 0x02, 0x04, 0x00, 0x74, 0xC0}, Form: ExtFormAmdVec3Half, Mem: 2, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel SDM Vol. 2C, VCVTBIASPH2BF8 (EVEX.NDS.128.NP.0F38.W0 74 /r, XMM destination, m128/m16bcst source)"},
	{Name: "VCVTBIASPH2BF8S", Summary: "Convert packed FP16 values plus a packed FP16 bias to packed BF8 values, saturating, half-width destination",
		Bytes: []byte{0x62, 0x05, 0x04, 0x40, 0x74, 0xC0}, Form: ExtFormAmdVec3Half, Mem: 2, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel SDM Vol. 2C, VCVTBIASPH2BF8S (EVEX.NDS.512.NP.MAP5.W0 74 /r, YMM destination, m512/m16bcst source)"},
	{Name: "VCVTBIASPH2BF8S", Summary: "Convert packed FP16 values plus a packed FP16 bias to packed BF8 values, saturating, half-width destination",
		Bytes: []byte{0x62, 0x05, 0x04, 0x20, 0x74, 0xC0}, Form: ExtFormAmdVec3Half, Mem: 2, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel SDM Vol. 2C, VCVTBIASPH2BF8S (EVEX.NDS.256.NP.MAP5.W0 74 /r, XMM destination, m256/m16bcst source)"},
	{Name: "VCVTBIASPH2BF8S", Summary: "Convert packed FP16 values plus a packed FP16 bias to packed BF8 values, saturating, half-width destination",
		Bytes: []byte{0x62, 0x05, 0x04, 0x00, 0x74, 0xC0}, Form: ExtFormAmdVec3Half, Mem: 2, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel SDM Vol. 2C, VCVTBIASPH2BF8S (EVEX.NDS.128.NP.MAP5.W0 74 /r, XMM destination, m128/m16bcst source)"},
	{Name: "VCVTBIASPH2HF8", Summary: "Convert packed FP16 values plus a packed FP16 bias to packed HF8 values, truncated, half-width destination",
		Bytes: []byte{0x62, 0x05, 0x04, 0x40, 0x18, 0xC0}, Form: ExtFormAmdVec3Half, Mem: 2, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel SDM Vol. 2C, VCVTBIASPH2HF8 (EVEX.NDS.512.NP.MAP5.W0 18 /r, YMM destination, m512/m16bcst source)"},
	{Name: "VCVTBIASPH2HF8", Summary: "Convert packed FP16 values plus a packed FP16 bias to packed HF8 values, truncated, half-width destination",
		Bytes: []byte{0x62, 0x05, 0x04, 0x20, 0x18, 0xC0}, Form: ExtFormAmdVec3Half, Mem: 2, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel SDM Vol. 2C, VCVTBIASPH2HF8 (EVEX.NDS.256.NP.MAP5.W0 18 /r, XMM destination, m256/m16bcst source)"},
	{Name: "VCVTBIASPH2HF8", Summary: "Convert packed FP16 values plus a packed FP16 bias to packed HF8 values, truncated, half-width destination",
		Bytes: []byte{0x62, 0x05, 0x04, 0x00, 0x18, 0xC0}, Form: ExtFormAmdVec3Half, Mem: 2, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel SDM Vol. 2C, VCVTBIASPH2HF8 (EVEX.NDS.128.NP.MAP5.W0 18 /r, XMM destination, m128/m16bcst source)"},
	{Name: "VCVTBIASPH2HF8S", Summary: "Convert packed FP16 values plus a packed FP16 bias to packed HF8 values, saturating, half-width destination",
		Bytes: []byte{0x62, 0x05, 0x04, 0x40, 0x1B, 0xC0}, Form: ExtFormAmdVec3Half, Mem: 2, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel SDM Vol. 2C, VCVTBIASPH2HF8S (EVEX.NDS.512.NP.MAP5.W0 1B /r, YMM destination, m512/m16bcst source)"},
	{Name: "VCVTBIASPH2HF8S", Summary: "Convert packed FP16 values plus a packed FP16 bias to packed HF8 values, saturating, half-width destination",
		Bytes: []byte{0x62, 0x05, 0x04, 0x20, 0x1B, 0xC0}, Form: ExtFormAmdVec3Half, Mem: 2, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel SDM Vol. 2C, VCVTBIASPH2HF8S (EVEX.NDS.256.NP.MAP5.W0 1B /r, XMM destination, m256/m16bcst source)"},
	{Name: "VCVTBIASPH2HF8S", Summary: "Convert packed FP16 values plus a packed FP16 bias to packed HF8 values, saturating, half-width destination",
		Bytes: []byte{0x62, 0x05, 0x04, 0x00, 0x1B, 0xC0}, Form: ExtFormAmdVec3Half, Mem: 2, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel SDM Vol. 2C, VCVTBIASPH2HF8S (EVEX.NDS.128.NP.MAP5.W0 1B /r, XMM destination, m128/m16bcst source)"},

	// The AVX-VNNI-INT16 dot products: VPDPWSUD and VPDPWSUDS, the
	// unsigned by signed word pairs whose accumulation saturates under the
	// S suffix, and VPDPWUSD and VPDPWUSDS, the signed by unsigned ones.
	// VEX.NDS.F3.0F38.W0 D2 and D3, and the 66-prefixed pair beside them:
	// the VEX word names the sixteen low registers alone, no write mask, no
	// broadcast and no rounding on it, and the memory shape reads its second
	// source plain, the m128 and m256 the manual spells.  The EVEX forms the
	// AVX10.2 specification adds beside every VEX row generalise the
	// register path: EVEX.NDS over the three vector lengths, registers 0-31,
	// the the explicit K write mask and the m32 broadcast factor.  The VEX rows
	// stay ahead of the EVEX ones in the table, so a low-register,
	// unmasked statement keeps the VEX bytes and a register above 15, a
	// ZMM class, a write mask or a broadcast resolves the EVEX row of the
	// same mnemonic, the first form that encodes winning.
	{Name: "VPDPWSUD", Summary: "Dot product of unsigned and signed 16-bit integers with 32-bit accumulation",
		Bytes: []byte{0xC4, 0x02, 0x02, 0xD2, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Vex: true, Feature: ExtFeatureVnniInt16,
		Ref: "Intel SDM Vol. 2C, VPDPWSUD (VEX.NDS.128.F3.0F38.W0 D2 /r)"},
	{Name: "VPDPWSUD", Summary: "Dot product of unsigned and signed 16-bit integers with 32-bit accumulation",
		Bytes: []byte{0xC4, 0x02, 0x06, 0xD2, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Vex: true, Feature: ExtFeatureVnniInt16,
		Ref: "Intel SDM Vol. 2C, VPDPWSUD (VEX.NDS.256.F3.0F38.W0 D2 /r)"},
	{Name: "VPDPWSUD", Summary: "Dot product of unsigned and signed 16-bit integers with 32-bit accumulation",
		Bytes: []byte{0x62, 0x02, 0x06, 0x00, 0xD2, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 4, Feature: ExtFeatureVnniInt16,
		Ref: "Intel SDM Vol. 2C, VPDPWSUD (EVEX.NDS.128.F3.0F38.W0 D2 /r)"},
	{Name: "VPDPWSUD", Summary: "Dot product of unsigned and signed 16-bit integers with 32-bit accumulation",
		Bytes: []byte{0x62, 0x02, 0x06, 0x20, 0xD2, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 4, Feature: ExtFeatureVnniInt16,
		Ref: "Intel SDM Vol. 2C, VPDPWSUD (EVEX.NDS.256.F3.0F38.W0 D2 /r)"},
	{Name: "VPDPWSUD", Summary: "Dot product of unsigned and signed 16-bit integers with 32-bit accumulation",
		Bytes: []byte{0x62, 0x02, 0x06, 0x40, 0xD2, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 4, Feature: ExtFeatureVnniInt16,
		Ref: "Intel SDM Vol. 2C, VPDPWSUD (EVEX.NDS.512.F3.0F38.W0 D2 /r)"},
	{Name: "VPDPWSUDS", Summary: "Dot product of unsigned and signed 16-bit integers, the accumulation saturating",
		Bytes: []byte{0xC4, 0x02, 0x02, 0xD3, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Vex: true, Feature: ExtFeatureVnniInt16,
		Ref: "Intel SDM Vol. 2C, VPDPWSUDS (VEX.NDS.128.F3.0F38.W0 D3 /r)"},
	{Name: "VPDPWSUDS", Summary: "Dot product of unsigned and signed 16-bit integers, the accumulation saturating",
		Bytes: []byte{0xC4, 0x02, 0x06, 0xD3, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Vex: true, Feature: ExtFeatureVnniInt16,
		Ref: "Intel SDM Vol. 2C, VPDPWSUDS (VEX.NDS.256.F3.0F38.W0 D3 /r)"},
	{Name: "VPDPWSUDS", Summary: "Dot product of unsigned and signed 16-bit integers, the accumulation saturating",
		Bytes: []byte{0x62, 0x02, 0x06, 0x00, 0xD3, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 4, Feature: ExtFeatureVnniInt16,
		Ref: "Intel SDM Vol. 2C, VPDPWSUDS (EVEX.NDS.128.F3.0F38.W0 D3 /r)"},
	{Name: "VPDPWSUDS", Summary: "Dot product of unsigned and signed 16-bit integers, the accumulation saturating",
		Bytes: []byte{0x62, 0x02, 0x06, 0x20, 0xD3, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 4, Feature: ExtFeatureVnniInt16,
		Ref: "Intel SDM Vol. 2C, VPDPWSUDS (EVEX.NDS.256.F3.0F38.W0 D3 /r)"},
	{Name: "VPDPWSUDS", Summary: "Dot product of unsigned and signed 16-bit integers, the accumulation saturating",
		Bytes: []byte{0x62, 0x02, 0x06, 0x40, 0xD3, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 4, Feature: ExtFeatureVnniInt16,
		Ref: "Intel SDM Vol. 2C, VPDPWSUDS (EVEX.NDS.512.F3.0F38.W0 D3 /r)"},
	{Name: "VPDPWUSD", Summary: "Dot product of signed and unsigned 16-bit integers with 32-bit accumulation",
		Bytes: []byte{0xC4, 0x02, 0x01, 0xD2, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Vex: true, Feature: ExtFeatureVnniInt16,
		Ref: "Intel SDM Vol. 2C, VPDPWUSD (VEX.NDS.128.66.0F38.W0 D2 /r)"},
	{Name: "VPDPWUSD", Summary: "Dot product of signed and unsigned 16-bit integers with 32-bit accumulation",
		Bytes: []byte{0xC4, 0x02, 0x05, 0xD2, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Vex: true, Feature: ExtFeatureVnniInt16,
		Ref: "Intel SDM Vol. 2C, VPDPWUSD (VEX.NDS.256.66.0F38.W0 D2 /r)"},
	{Name: "VPDPWUSD", Summary: "Dot product of signed and unsigned 16-bit integers with 32-bit accumulation",
		Bytes: []byte{0x62, 0x02, 0x05, 0x00, 0xD2, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 4, Feature: ExtFeatureVnniInt16,
		Ref: "Intel SDM Vol. 2C, VPDPWUSD (EVEX.NDS.128.66.0F38.W0 D2 /r)"},
	{Name: "VPDPWUSD", Summary: "Dot product of signed and unsigned 16-bit integers with 32-bit accumulation",
		Bytes: []byte{0x62, 0x02, 0x05, 0x20, 0xD2, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 4, Feature: ExtFeatureVnniInt16,
		Ref: "Intel SDM Vol. 2C, VPDPWUSD (EVEX.NDS.256.66.0F38.W0 D2 /r)"},
	{Name: "VPDPWUSD", Summary: "Dot product of signed and unsigned 16-bit integers with 32-bit accumulation",
		Bytes: []byte{0x62, 0x02, 0x05, 0x40, 0xD2, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 4, Feature: ExtFeatureVnniInt16,
		Ref: "Intel SDM Vol. 2C, VPDPWUSD (EVEX.NDS.512.66.0F38.W0 D2 /r)"},
	{Name: "VPDPWUSDS", Summary: "Dot product of signed and unsigned 16-bit integers, the accumulation saturating",
		Bytes: []byte{0xC4, 0x02, 0x01, 0xD3, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Vex: true, Feature: ExtFeatureVnniInt16,
		Ref: "Intel SDM Vol. 2C, VPDPWUSDS (VEX.NDS.128.66.0F38.W0 D3 /r)"},
	{Name: "VPDPWUSDS", Summary: "Dot product of signed and unsigned 16-bit integers, the accumulation saturating",
		Bytes: []byte{0xC4, 0x02, 0x05, 0xD3, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Vex: true, Feature: ExtFeatureVnniInt16,
		Ref: "Intel SDM Vol. 2C, VPDPWUSDS (VEX.NDS.256.66.0F38.W0 D3 /r)"},
	{Name: "VPDPWUSDS", Summary: "Dot product of signed and unsigned 16-bit integers, the accumulation saturating",
		Bytes: []byte{0x62, 0x02, 0x05, 0x00, 0xD3, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 4, Feature: ExtFeatureVnniInt16,
		Ref: "Intel SDM Vol. 2C, VPDPWUSDS (EVEX.NDS.128.66.0F38.W0 D3 /r)"},
	{Name: "VPDPWUSDS", Summary: "Dot product of signed and unsigned 16-bit integers, the accumulation saturating",
		Bytes: []byte{0x62, 0x02, 0x05, 0x20, 0xD3, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 4, Feature: ExtFeatureVnniInt16,
		Ref: "Intel SDM Vol. 2C, VPDPWUSDS (EVEX.NDS.256.66.0F38.W0 D3 /r)"},
	{Name: "VPDPWUSDS", Summary: "Dot product of signed and unsigned 16-bit integers, the accumulation saturating",
		Bytes: []byte{0x62, 0x02, 0x05, 0x40, 0xD3, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 4, Feature: ExtFeatureVnniInt16,
		Ref: "Intel SDM Vol. 2C, VPDPWUSDS (EVEX.NDS.512.66.0F38.W0 D3 /r)"},

	// The SM4 family: the four-round key expansion and the four-round
	// encryption of the Chinese block cipher, one 128-bit lane per register
	// whatever the vector length.  The two mnemonics share the opcode DA in
	// 0F38.W0 and split by mandatory prefix, the key expansion carrying F3 and
	// the encryption rounds F2, the split the ISE opcode tables and the local
	// GNU assembler lay down identically.  The VEX rows carry the 128- and
	// 256-bit widths the SM4 extension spells over the C4 escape, the EVEX
	// ones the three lengths AVX10 adds over registers 0-31; the VEX rows stay
	// ahead of the EVEX ones in the table, so a low-register statement keeps
	// the VEX bytes and a register above 15 resolves the EVEX row of the same
	// mnemonic.  The entries take no write mask and no broadcast: the ISE
	// leaves EVEX.aaa and EVEX.b out of the encodings, the GNU assembler
	// refusing the decorations the same way ("unsupported masking for
	// `vsm4key4'"), and the memory shape reads its second source plain, the
	// m128, m256 and m512 the tables spell.
	{Name: "VSM4KEY4", Summary: "Perform four rounds of SM4 key expansion",
		Bytes: []byte{0xC4, 0x02, 0x02, 0xDA, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Vex: true, Feature: ExtFeatureSM4,
		Ref: "Intel ISE 319433-062, VSM4KEY4 (VEX.NDS.128.F3.0F38.W0 DA /r)"},
	{Name: "VSM4KEY4", Summary: "Perform four rounds of SM4 key expansion",
		Bytes: []byte{0xC4, 0x02, 0x06, 0xDA, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Vex: true, Feature: ExtFeatureSM4,
		Ref: "Intel ISE 319433-062, VSM4KEY4 (VEX.NDS.256.F3.0F38.W0 DA /r)"},
	{Name: "VSM4KEY4", Summary: "Perform four rounds of SM4 key expansion",
		Bytes: []byte{0x62, 0x02, 0x06, 0x00, 0xDA, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Feature: ExtFeatureSM4,
		Ref: "Intel ISE 319433-062, VSM4KEY4 (EVEX.NDS.128.F3.0F38.W0 DA /r)"},
	{Name: "VSM4KEY4", Summary: "Perform four rounds of SM4 key expansion",
		Bytes: []byte{0x62, 0x02, 0x06, 0x20, 0xDA, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Feature: ExtFeatureSM4,
		Ref: "Intel ISE 319433-062, VSM4KEY4 (EVEX.NDS.256.F3.0F38.W0 DA /r)"},
	{Name: "VSM4KEY4", Summary: "Perform four rounds of SM4 key expansion",
		Bytes: []byte{0x62, 0x02, 0x06, 0x40, 0xDA, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Feature: ExtFeatureSM4,
		Ref: "Intel ISE 319433-062, VSM4KEY4 (EVEX.NDS.512.F3.0F38.W0 DA /r)"},
	{Name: "VSM4RNDS4", Summary: "Perform four rounds of SM4 encryption",
		Bytes: []byte{0xC4, 0x02, 0x03, 0xDA, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Vex: true, Feature: ExtFeatureSM4,
		Ref: "Intel ISE 319433-062, VSM4RNDS4 (VEX.NDS.128.F2.0F38.W0 DA /r)"},
	{Name: "VSM4RNDS4", Summary: "Perform four rounds of SM4 encryption",
		Bytes: []byte{0xC4, 0x02, 0x07, 0xDA, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Vex: true, Feature: ExtFeatureSM4,
		Ref: "Intel ISE 319433-062, VSM4RNDS4 (VEX.NDS.256.F2.0F38.W0 DA /r)"},
	{Name: "VSM4RNDS4", Summary: "Perform four rounds of SM4 encryption",
		Bytes: []byte{0x62, 0x02, 0x07, 0x00, 0xDA, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Feature: ExtFeatureSM4,
		Ref: "Intel ISE 319433-062, VSM4RNDS4 (EVEX.NDS.128.F2.0F38.W0 DA /r)"},
	{Name: "VSM4RNDS4", Summary: "Perform four rounds of SM4 encryption",
		Bytes: []byte{0x62, 0x02, 0x07, 0x20, 0xDA, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Feature: ExtFeatureSM4,
		Ref: "Intel ISE 319433-062, VSM4RNDS4 (EVEX.NDS.256.F2.0F38.W0 DA /r)"},
	{Name: "VSM4RNDS4", Summary: "Perform four rounds of SM4 encryption",
		Bytes: []byte{0x62, 0x02, 0x07, 0x40, 0xDA, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Feature: ExtFeatureSM4,
		Ref: "Intel ISE 319433-062, VSM4RNDS4 (EVEX.NDS.512.F2.0F38.W0 DA /r)"},

	// The AVX-VNNI-INT8 dot products AVX10.2 adds beside the 66-prefixed pair
	// the toolchain already knows: the four byte-lane sign pairings the word
	// family carries, signed by unsigned, unsigned by unsigned and signed by
	// signed, each with the saturating S twin.  The opcodes split the
	// mandatory prefixes over 50 and 51 in 0F38.W0, F3 the plain signed by
	// unsigned pair, no prefix at all the unsigned by unsigned one and F2 the
	// signed by signed one, the split the ISE opcode tables and the local GNU
	// assembler lay down identically.  Like the INT16 family, the VEX rows
	// carry the 128- and 256-bit widths over the C4 escape and stay ahead of
	// the EVEX ones in the table, so a low-register statement keeps the VEX
	// bytes and a register above 15, the ZMM class, a write mask or a
	// broadcast resolves the EVEX row of the same mnemonic, the three vector
	// lengths, registers 0-31, the the explicit K write mask and the m32 broadcast factor
	// broadcast among them.
	{Name: "VPDPBSUD", Summary: "Dot product of signed and unsigned 8-bit integers with 32-bit accumulation",
		Bytes: []byte{0xC4, 0x02, 0x02, 0x50, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Vex: true, Feature: ExtFeatureVnniInt8,
		Ref: "Intel SDM Vol. 2C, VPDPBSUD (VEX.NDS.128.F3.0F38.W0 50 /r)"},
	{Name: "VPDPBSUD", Summary: "Dot product of signed and unsigned 8-bit integers with 32-bit accumulation",
		Bytes: []byte{0xC4, 0x02, 0x06, 0x50, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Vex: true, Feature: ExtFeatureVnniInt8,
		Ref: "Intel SDM Vol. 2C, VPDPBSUD (VEX.NDS.256.F3.0F38.W0 50 /r)"},
	{Name: "VPDPBSUD", Summary: "Dot product of signed and unsigned 8-bit integers with 32-bit accumulation",
		Bytes: []byte{0x62, 0x02, 0x06, 0x00, 0x50, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 4, Feature: ExtFeatureVnniInt8,
		Ref: "Intel SDM Vol. 2C, VPDPBSUD (EVEX.NDS.128.F3.0F38.W0 50 /r)"},
	{Name: "VPDPBSUD", Summary: "Dot product of signed and unsigned 8-bit integers with 32-bit accumulation",
		Bytes: []byte{0x62, 0x02, 0x06, 0x20, 0x50, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 4, Feature: ExtFeatureVnniInt8,
		Ref: "Intel SDM Vol. 2C, VPDPBSUD (EVEX.NDS.256.F3.0F38.W0 50 /r)"},
	{Name: "VPDPBSUD", Summary: "Dot product of signed and unsigned 8-bit integers with 32-bit accumulation",
		Bytes: []byte{0x62, 0x02, 0x06, 0x40, 0x50, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 4, Feature: ExtFeatureVnniInt8,
		Ref: "Intel SDM Vol. 2C, VPDPBSUD (EVEX.NDS.512.F3.0F38.W0 50 /r)"},
	{Name: "VPDPBSUDS", Summary: "Dot product of signed and unsigned 8-bit integers, the accumulation saturating",
		Bytes: []byte{0xC4, 0x02, 0x02, 0x51, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Vex: true, Feature: ExtFeatureVnniInt8,
		Ref: "Intel SDM Vol. 2C, VPDPBSUDS (VEX.NDS.128.F3.0F38.W0 51 /r)"},
	{Name: "VPDPBSUDS", Summary: "Dot product of signed and unsigned 8-bit integers, the accumulation saturating",
		Bytes: []byte{0xC4, 0x02, 0x06, 0x51, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Vex: true, Feature: ExtFeatureVnniInt8,
		Ref: "Intel SDM Vol. 2C, VPDPBSUDS (VEX.NDS.256.F3.0F38.W0 51 /r)"},
	{Name: "VPDPBSUDS", Summary: "Dot product of signed and unsigned 8-bit integers, the accumulation saturating",
		Bytes: []byte{0x62, 0x02, 0x06, 0x00, 0x51, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 4, Feature: ExtFeatureVnniInt8,
		Ref: "Intel SDM Vol. 2C, VPDPBSUDS (EVEX.NDS.128.F3.0F38.W0 51 /r)"},
	{Name: "VPDPBSUDS", Summary: "Dot product of signed and unsigned 8-bit integers, the accumulation saturating",
		Bytes: []byte{0x62, 0x02, 0x06, 0x20, 0x51, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 4, Feature: ExtFeatureVnniInt8,
		Ref: "Intel SDM Vol. 2C, VPDPBSUDS (EVEX.NDS.256.F3.0F38.W0 51 /r)"},
	{Name: "VPDPBSUDS", Summary: "Dot product of signed and unsigned 8-bit integers, the accumulation saturating",
		Bytes: []byte{0x62, 0x02, 0x06, 0x40, 0x51, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 4, Feature: ExtFeatureVnniInt8,
		Ref: "Intel SDM Vol. 2C, VPDPBSUDS (EVEX.NDS.512.F3.0F38.W0 51 /r)"},
	{Name: "VPDPBUUD", Summary: "Dot product of unsigned 8-bit integers with 32-bit accumulation",
		Bytes: []byte{0xC4, 0x02, 0x00, 0x50, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Vex: true, Feature: ExtFeatureVnniInt8,
		Ref: "Intel SDM Vol. 2C, VPDPBUUD (VEX.NDS.128.0F38.W0 50 /r)"},
	{Name: "VPDPBUUD", Summary: "Dot product of unsigned 8-bit integers with 32-bit accumulation",
		Bytes: []byte{0xC4, 0x02, 0x04, 0x50, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Vex: true, Feature: ExtFeatureVnniInt8,
		Ref: "Intel SDM Vol. 2C, VPDPBUUD (VEX.NDS.256.0F38.W0 50 /r)"},
	{Name: "VPDPBUUD", Summary: "Dot product of unsigned 8-bit integers with 32-bit accumulation",
		Bytes: []byte{0x62, 0x02, 0x04, 0x00, 0x50, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 4, Feature: ExtFeatureVnniInt8,
		Ref: "Intel SDM Vol. 2C, VPDPBUUD (EVEX.NDS.128.0F38.W0 50 /r)"},
	{Name: "VPDPBUUD", Summary: "Dot product of unsigned 8-bit integers with 32-bit accumulation",
		Bytes: []byte{0x62, 0x02, 0x04, 0x20, 0x50, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 4, Feature: ExtFeatureVnniInt8,
		Ref: "Intel SDM Vol. 2C, VPDPBUUD (EVEX.NDS.256.0F38.W0 50 /r)"},
	{Name: "VPDPBUUD", Summary: "Dot product of unsigned 8-bit integers with 32-bit accumulation",
		Bytes: []byte{0x62, 0x02, 0x04, 0x40, 0x50, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 4, Feature: ExtFeatureVnniInt8,
		Ref: "Intel SDM Vol. 2C, VPDPBUUD (EVEX.NDS.512.0F38.W0 50 /r)"},
	{Name: "VPDPBUUDS", Summary: "Dot product of unsigned 8-bit integers, the accumulation saturating",
		Bytes: []byte{0xC4, 0x02, 0x00, 0x51, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Vex: true, Feature: ExtFeatureVnniInt8,
		Ref: "Intel SDM Vol. 2C, VPDPBUUDS (VEX.NDS.128.0F38.W0 51 /r)"},
	{Name: "VPDPBUUDS", Summary: "Dot product of unsigned 8-bit integers, the accumulation saturating",
		Bytes: []byte{0xC4, 0x02, 0x04, 0x51, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Vex: true, Feature: ExtFeatureVnniInt8,
		Ref: "Intel SDM Vol. 2C, VPDPBUUDS (VEX.NDS.256.0F38.W0 51 /r)"},
	{Name: "VPDPBUUDS", Summary: "Dot product of unsigned 8-bit integers, the accumulation saturating",
		Bytes: []byte{0x62, 0x02, 0x04, 0x00, 0x51, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 4, Feature: ExtFeatureVnniInt8,
		Ref: "Intel SDM Vol. 2C, VPDPBUUDS (EVEX.NDS.128.0F38.W0 51 /r)"},
	{Name: "VPDPBUUDS", Summary: "Dot product of unsigned 8-bit integers, the accumulation saturating",
		Bytes: []byte{0x62, 0x02, 0x04, 0x20, 0x51, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 4, Feature: ExtFeatureVnniInt8,
		Ref: "Intel SDM Vol. 2C, VPDPBUUDS (EVEX.NDS.256.0F38.W0 51 /r)"},
	{Name: "VPDPBUUDS", Summary: "Dot product of unsigned 8-bit integers, the accumulation saturating",
		Bytes: []byte{0x62, 0x02, 0x04, 0x40, 0x51, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 4, Feature: ExtFeatureVnniInt8,
		Ref: "Intel SDM Vol. 2C, VPDPBUUDS (EVEX.NDS.512.0F38.W0 51 /r)"},
	{Name: "VPDPBSSD", Summary: "Dot product of signed 8-bit integers with 32-bit accumulation",
		Bytes: []byte{0xC4, 0x02, 0x03, 0x50, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Vex: true, Feature: ExtFeatureVnniInt8,
		Ref: "Intel SDM Vol. 2C, VPDPBSSD (VEX.NDS.128.F2.0F38.W0 50 /r)"},
	{Name: "VPDPBSSD", Summary: "Dot product of signed 8-bit integers with 32-bit accumulation",
		Bytes: []byte{0xC4, 0x02, 0x07, 0x50, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Vex: true, Feature: ExtFeatureVnniInt8,
		Ref: "Intel SDM Vol. 2C, VPDPBSSD (VEX.NDS.256.F2.0F38.W0 50 /r)"},
	{Name: "VPDPBSSD", Summary: "Dot product of signed 8-bit integers with 32-bit accumulation",
		Bytes: []byte{0x62, 0x02, 0x07, 0x00, 0x50, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 4, Feature: ExtFeatureVnniInt8,
		Ref: "Intel SDM Vol. 2C, VPDPBSSD (EVEX.NDS.128.F2.0F38.W0 50 /r)"},
	{Name: "VPDPBSSD", Summary: "Dot product of signed 8-bit integers with 32-bit accumulation",
		Bytes: []byte{0x62, 0x02, 0x07, 0x20, 0x50, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 4, Feature: ExtFeatureVnniInt8,
		Ref: "Intel SDM Vol. 2C, VPDPBSSD (EVEX.NDS.256.F2.0F38.W0 50 /r)"},
	{Name: "VPDPBSSD", Summary: "Dot product of signed 8-bit integers with 32-bit accumulation",
		Bytes: []byte{0x62, 0x02, 0x07, 0x40, 0x50, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 4, Feature: ExtFeatureVnniInt8,
		Ref: "Intel SDM Vol. 2C, VPDPBSSD (EVEX.NDS.512.F2.0F38.W0 50 /r)"},
	{Name: "VPDPBSSDS", Summary: "Dot product of signed 8-bit integers, the accumulation saturating",
		Bytes: []byte{0xC4, 0x02, 0x03, 0x51, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Vex: true, Feature: ExtFeatureVnniInt8,
		Ref: "Intel SDM Vol. 2C, VPDPBSSDS (VEX.NDS.128.F2.0F38.W0 51 /r)"},
	{Name: "VPDPBSSDS", Summary: "Dot product of signed 8-bit integers, the accumulation saturating",
		Bytes: []byte{0xC4, 0x02, 0x07, 0x51, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Vex: true, Feature: ExtFeatureVnniInt8,
		Ref: "Intel SDM Vol. 2C, VPDPBSSDS (VEX.NDS.256.F2.0F38.W0 51 /r)"},
	{Name: "VPDPBSSDS", Summary: "Dot product of signed 8-bit integers, the accumulation saturating",
		Bytes: []byte{0x62, 0x02, 0x07, 0x00, 0x51, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 4, Feature: ExtFeatureVnniInt8,
		Ref: "Intel SDM Vol. 2C, VPDPBSSDS (EVEX.NDS.128.F2.0F38.W0 51 /r)"},
	{Name: "VPDPBSSDS", Summary: "Dot product of signed 8-bit integers, the accumulation saturating",
		Bytes: []byte{0x62, 0x02, 0x07, 0x20, 0x51, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 4, Feature: ExtFeatureVnniInt8,
		Ref: "Intel SDM Vol. 2C, VPDPBSSDS (EVEX.NDS.256.F2.0F38.W0 51 /r)"},
	{Name: "VPDPBSSDS", Summary: "Dot product of signed 8-bit integers, the accumulation saturating",
		Bytes: []byte{0x62, 0x02, 0x07, 0x40, 0x51, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 4, Feature: ExtFeatureVnniInt8,
		Ref: "Intel SDM Vol. 2C, VPDPBSSDS (EVEX.NDS.512.F2.0F38.W0 51 /r)"},

	// The AVX-VNNI core rows: VPDPBUSD, VPDPBUSDS, VPDPWSSD and VPDPWSSDS
	// over the two-byte VEX escape, the words a machine with the AVX-VNNI
	// CPUID bit and no AVX-512 executes.  VEX.NDS.128 and VEX.NDS.256,
	// 66.0F38.W0, opcodes 50 the dword lanes of the byte pairs and 52 the
	// word pairs, the S suffix carrying the saturating accumulator of each.
	// The generated table carries the same mnemonics for their EVEX forms
	// alone, so these are the only rows the layer registers: a low-register,
	// unmasked statement resolves the VEX word and everything else (a
	// register above 15, the ZMM class, a write mask, a broadcast) falls
	// through to the main encoders byte for byte.  The rows keep the SDM's
	// canonical operand roles, the first source riding VEX.vvvv and the
	// second the r/m field, the words the local GNU assembler's {vex}
	// spellings produce and the golden vectors quote; the toolchain's own
	// EVEX rows map the two sources the other way round, which the lane
	// arithmetic cannot tell apart, the byte-level products of a dot product
	// being symmetric in their factors.
	{Name: "VPDPBUSD", Summary: "Dot product of unsigned and signed 8-bit integers with 32-bit accumulation",
		Bytes: []byte{0xC4, 0x02, 0x01, 0x50, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Vex: true, Feature: ExtFeatureVnni,
		Ref: "Intel SDM Vol. 2C, VPDPBUSD (VEX.NDS.128.66.0F38.W0 50 /r)"},
	{Name: "VPDPBUSD", Summary: "Dot product of unsigned and signed 8-bit integers with 32-bit accumulation",
		Bytes: []byte{0xC4, 0x02, 0x05, 0x50, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Vex: true, Feature: ExtFeatureVnni,
		Ref: "Intel SDM Vol. 2C, VPDPBUSD (VEX.NDS.256.66.0F38.W0 50 /r)"},
	{Name: "VPDPBUSDS", Summary: "Dot product of unsigned and signed 8-bit integers, the accumulation saturating",
		Bytes: []byte{0xC4, 0x02, 0x01, 0x51, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Vex: true, Feature: ExtFeatureVnni,
		Ref: "Intel SDM Vol. 2C, VPDPBUSDS (VEX.NDS.128.66.0F38.W0 51 /r)"},
	{Name: "VPDPBUSDS", Summary: "Dot product of unsigned and signed 8-bit integers, the accumulation saturating",
		Bytes: []byte{0xC4, 0x02, 0x05, 0x51, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Vex: true, Feature: ExtFeatureVnni,
		Ref: "Intel SDM Vol. 2C, VPDPBUSDS (VEX.NDS.256.66.0F38.W0 51 /r)"},
	{Name: "VPDPWSSD", Summary: "Dot product of signed 16-bit integers with 32-bit accumulation",
		Bytes: []byte{0xC4, 0x02, 0x01, 0x52, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Vex: true, Feature: ExtFeatureVnni,
		Ref: "Intel SDM Vol. 2C, VPDPWSSD (VEX.NDS.128.66.0F38.W0 52 /r)"},
	{Name: "VPDPWSSD", Summary: "Dot product of signed 16-bit integers with 32-bit accumulation",
		Bytes: []byte{0xC4, 0x02, 0x05, 0x52, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Vex: true, Feature: ExtFeatureVnni,
		Ref: "Intel SDM Vol. 2C, VPDPWSSD (VEX.NDS.256.66.0F38.W0 52 /r)"},
	{Name: "VPDPWSSDS", Summary: "Dot product of signed 16-bit integers, the accumulation saturating",
		Bytes: []byte{0xC4, 0x02, 0x01, 0x53, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Vex: true, Feature: ExtFeatureVnni,
		Ref: "Intel SDM Vol. 2C, VPDPWSSDS (VEX.NDS.128.66.0F38.W0 53 /r)"},
	{Name: "VPDPWSSDS", Summary: "Dot product of signed 16-bit integers, the accumulation saturating",
		Bytes: []byte{0xC4, 0x02, 0x05, 0x53, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Vex: true, Feature: ExtFeatureVnni,
		Ref: "Intel SDM Vol. 2C, VPDPWSSDS (VEX.NDS.256.66.0F38.W0 53 /r)"},

	// The AVX-IFMA VEX rows: the two 52-bit multiply-adds the AVX512-IFMA52
	// extension carries in EVEX, spelled over the two-byte VEX escape so a
	// machine without AVX-512 runs them on the AVX-IFMA CPUID bit alone.
	// VEX.NDS.128 and VEX.NDS.256, 66.0F38.W1, opcodes B4 the low product
	// and B5 the high one; the mandatory prefix is the 66 the VEX word
	// carries where the EVEX twin prefixes F2.  These are the only forms the
	// layer registers: the EVEX rows of the same mnemonics live in the
	// generated table, the main encoders serve them, and a statement the
	// VEX rows refuse (a register above 15, the ZMM class, a write mask, a
	// broadcast) falls through to them.  The local GNU assembler encodes the
	// VEX spellings behind its {vex} prefix and its words are the oracle the
	// golden vectors quote; the SDM instruction entries carry the same
	// VEX.NDS.66.0F38.W1 rows.
	{Name: "VPMADD52LUQ", Summary: "Multiply 52-bit integers and add the low half of each product",
		Bytes: []byte{0xC4, 0x02, 0x81, 0xB4, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Vex: true, Feature: ExtFeatureAvxIfma,
		Ref: "Intel SDM Vol. 2C, VPMADD52LUQ (VEX.NDS.128.66.0F38.W1 B4 /r)"},
	{Name: "VPMADD52LUQ", Summary: "Multiply 52-bit integers and add the low half of each product",
		Bytes: []byte{0xC4, 0x02, 0x85, 0xB4, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Vex: true, Feature: ExtFeatureAvxIfma,
		Ref: "Intel SDM Vol. 2C, VPMADD52LUQ (VEX.NDS.256.66.0F38.W1 B4 /r)"},
	{Name: "VPMADD52HUQ", Summary: "Multiply 52-bit integers and add the high half of each product",
		Bytes: []byte{0xC4, 0x02, 0x81, 0xB5, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Vex: true, Feature: ExtFeatureAvxIfma,
		Ref: "Intel SDM Vol. 2C, VPMADD52HUQ (VEX.NDS.128.66.0F38.W1 B5 /r)"},
	{Name: "VPMADD52HUQ", Summary: "Multiply 52-bit integers and add the high half of each product",
		Bytes: []byte{0xC4, 0x02, 0x85, 0xB5, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Vex: true, Feature: ExtFeatureAvxIfma,
		Ref: "Intel SDM Vol. 2C, VPMADD52HUQ (VEX.NDS.256.66.0F38.W1 B5 /r)"},

	// The AVX512-FP16 class tests: VFPCLASSPH and its scalar mirror
	// VFPCLASSSH, the imm8 class mask the FP16 set carries into the AVX512DQ
	// class-test shape, EVEX.F3.0F3A.W0 66 and 67 /r /ib, one bit per class
	// of ExtFP16ClassBits and no reserved bit in the byte.  The register
	// forms carry no first source, so vvvv stays unused and the tested vector
	// rides the r/m field; the destination is an opmask register, written
	// under the merge mask alone (GNU as 2.46.1 refuses the zeroing on every
	// k destination, "unsupported masking for `vfpclassph'", measured
	// 2026-10-17), and the scalar m16 reads plain while GNU refuses its
	// broadcast outright ("unsupported broadcast for `vfpclasssh'", measured
	// the same day).  The packed memory forms GNU accepts only under the
	// length suffix its syntax demands, the words the local assembler lays
	// down under -march=znver6: the register form alone names its length, so
	// the plain mnemonic with a memory operand is ambiguous and GNU refuses
	// it ("operand size mismatch for `vfpclassph'", measured the same day),
	// a refusal the plain rows keep by taking no memory operand.  The
	// suffixed mnemonics follow the toolchain's own naming for exactly this
	// shape, its VFPCLASSPSX, VFPCLASSPSY and VFPCLASSPSZ spellings the
	// live go tool asm accepts for the PS family beside the plain
	// VFPCLASSSS scalar (measured 2026-10-17); every golden row below quotes
	// the local GNU assembler's word byte for byte.
	{Name: "VFPCLASSPH", Summary: "Test packed FP16 values for the classes an imm8 mask names, into an opmask",
		Bytes: []byte{0x62, 0x03, 0x04, 0x00, 0x66, 0xC0}, Form: ExtFormAmdMask1Imm, Mask: true, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VFPCLASSPH (EVEX.128.F3.0F3A.W0 66 /r /ib)"},
	{Name: "VFPCLASSPH", Summary: "Test packed FP16 values for the classes an imm8 mask names, into an opmask",
		Bytes: []byte{0x62, 0x03, 0x04, 0x20, 0x66, 0xC0}, Form: ExtFormAmdMask1Imm, Mask: true, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VFPCLASSPH (EVEX.256.F3.0F3A.W0 66 /r /ib)"},
	{Name: "VFPCLASSPH", Summary: "Test packed FP16 values for the classes an imm8 mask names, into an opmask",
		Bytes: []byte{0x62, 0x03, 0x04, 0x40, 0x66, 0xC0}, Form: ExtFormAmdMask1Imm, Mask: true, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VFPCLASSPH (EVEX.512.F3.0F3A.W0 66 /r /ib)"},
	{Name: "VFPCLASSPHX", Summary: "Test 128-bit packed FP16 memory for the classes an imm8 mask names, into an opmask",
		Bytes: []byte{0x62, 0x03, 0x04, 0x00, 0x66, 0xC0}, Form: ExtFormAmdMask1Imm, Mem: 2, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VFPCLASSPH (EVEX.128.F3.0F3A.W0 66 /r /ib, m128 source, the length-suffixed spelling)"},
	{Name: "VFPCLASSPHY", Summary: "Test 256-bit packed FP16 memory for the classes an imm8 mask names, into an opmask",
		Bytes: []byte{0x62, 0x03, 0x04, 0x20, 0x66, 0xC0}, Form: ExtFormAmdMask1Imm, Mem: 2, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VFPCLASSPH (EVEX.256.F3.0F3A.W0 66 /r /ib, m256 source, the length-suffixed spelling)"},
	{Name: "VFPCLASSPHZ", Summary: "Test 512-bit packed FP16 memory for the classes an imm8 mask names, into an opmask",
		Bytes: []byte{0x62, 0x03, 0x04, 0x40, 0x66, 0xC0}, Form: ExtFormAmdMask1Imm, Mem: 2, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VFPCLASSPH (EVEX.512.F3.0F3A.W0 66 /r /ib, m512 source, the length-suffixed spelling)"},
	{Name: "VFPCLASSSH", Summary: "Test a scalar FP16 value for the classes an imm8 mask names, into an opmask",
		Bytes: []byte{0x62, 0x03, 0x04, 0x00, 0x67, 0xC0}, Form: ExtFormAmdMask1Imm, Mem: 2, Mask: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel SDM Vol. 2C, VFPCLASSSH (EVEX.LIG.F3.0F3A.W0 67 /r /ib)"},

	// The SM3 family: the message expansion and the two-round compression
	// of the Chinese hash standard, one 128-bit lane per register over the
	// two-byte VEX escape alone, the XMM class the ISE spells and no EVEX
	// row behind it.  The two message-expansion mnemonics share the opcode
	// DA in 0F38.W0 and split by mandatory prefix, the expansion of the
	// first round carrying none and of the second 66; the compression is
	// 66.0F3A.W0 DE /r /ib, its control byte the leading immediate the
	// reference listings write first.  go tool asm knows none of the family
	// (measured 2026-10-17, "unrecognized instruction \"VSM3MSG1\"" on
	// go1.27.2) and the local GNU assembler (2.46.1, -march=corei7+sm3) is
	// the oracle; every golden vector quotes its word byte for byte, and
	// the words under znver6 refuse ("`vsm3msg1' is not supported on
	// `znver6'", measured the same day): no AMD CPU the table names carries
	// the extension.
	{Name: "VSM3MSG1", Summary: "Perform one round of the SM3 message expansion",
		Bytes: []byte{0xC4, 0x02, 0x00, 0xDA, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Vex: true, Feature: ExtFeatureSM3,
		Ref: "Intel ISE 319433-062, VSM3MSG1 (VEX.NDS.128.0F38.W0 DA /r, unprefixed)"},
	{Name: "VSM3MSG2", Summary: "Perform the second round of the SM3 message expansion",
		Bytes: []byte{0xC4, 0x02, 0x01, 0xDA, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Vex: true, Feature: ExtFeatureSM3,
		Ref: "Intel ISE 319433-062, VSM3MSG2 (VEX.NDS.128.66.0F38.W0 DA /r, 66-prefixed)"},
	{Name: "VSM3RNDS2", Summary: "Perform two rounds of SM3 compression under an imm8 control",
		Bytes: []byte{0xC4, 0x03, 0x01, 0xDE, 0xC0}, Form: ExtFormAmdVec3Imm, Mem: 3, Vex: true, Feature: ExtFeatureSM3,
		Ref: "Intel ISE 319433-062, VSM3RNDS2 (VEX.NDS.128.66.0F3A.W0 DE /r /ib)"},

	// The MOVDIRI family: the doubleword and quadword direct store, the
	// write the WC protocol carries without caching, NP 0F 38 F9 /r over the
	// legacy escape with no mandatory prefix at all.  go tool asm knows the
	// mnemonic no more than its family (measured 2026-10-18, "unrecognized
	// instruction \"MOVDIRI\"" on go1.27.2) and the local GNU assembler
	// (2.46.1) is the oracle: the two rows below quote its word byte for
	// byte, the W1 row nothing but the REX byte the head lays between the
	// absent prefix and the escape.  The memory destination is mandatory, the
	// ModR/M mod field the manual never lets reach 11, and the register the
	// reg field carries takes its REX.R extension alone beside the 32-bit
	// row, the SDM's "REX.R permits access to additional registers" while
	// REX.W alone promotes the store to the quadword row.  The FS and GS
	// overrides prefix the store like any memory destination: the oracle
	// takes them (as 2.46.1 lays 64 before the escape on
	// "movdiri %eax,%fs:0x1234", measured 2026-10-21, and its objdump
	// decodes the word back), go tool asm has no verdict of its own, and
	// the layer lays the byte the same way.
	{Name: "MOVDIRI", Summary: "Store a doubleword register to memory as a direct store",
		Bytes: []byte{0x00, 0x00, 0x0F, 0x38, 0xF9, 0xC0}, Form: ExtFormAmdGprMem, Feature: ExtFeatureMovdiri,
		Ref: "Intel SDM Vol. 2A, MOVDIRI (NP 0F 38 F9 /r)"},
	{Name: "MOVDIRI", Summary: "Store a quadword register to memory as a direct store",
		Bytes: []byte{0x08, 0x00, 0x0F, 0x38, 0xF9, 0xC0}, Form: ExtFormAmdGprMem, Feature: ExtFeatureMovdiri,
		Ref: "Intel SDM Vol. 2A, MOVDIRI (NP REX.W 0F 38 F9 /r)"},

	// The RAO-INT family: the ordered read-modify-writes, the read of memory
	// and the write of the result guaranteed to arrive as one operation,
	// four mnemonics sharing opcode FC in 0F38 and splitting by mandatory
	// prefix the way the ISE opcode tables and the local GNU assembler (its
	// oracle, 2.46.1, whose words the golden vectors quote byte for byte)
	// lay them down: no prefix at all for the addition, 66 for the and, F2
	// for the or and F3 for the exclusive or, each with the REX.W row beside
	// it for the quadword form.  go tool asm knows none of them (measured
	// 2026-10-18, "unrecognized instruction \"AADD\"" on go1.27.2).  The
	// memory destination is mandatory and the register rides the ModR/M reg
	// field, the read-modify-write shape the same the direct store carries.
	{Name: "AADD", Summary: "Add a general register to memory as an ordered read-modify-write",
		Bytes: []byte{0x00, 0x00, 0x0F, 0x38, 0xFC, 0xC0}, Form: ExtFormAmdGprMem, Feature: ExtFeatureRAOInt,
		Ref: "Intel ISE 319433-062, AADD (NP 0F 38 FC /r)"},
	{Name: "AADD", Summary: "Add a general register to memory as an ordered read-modify-write",
		Bytes: []byte{0x08, 0x00, 0x0F, 0x38, 0xFC, 0xC0}, Form: ExtFormAmdGprMem, Feature: ExtFeatureRAOInt,
		Ref: "Intel ISE 319433-062, AADD (NP REX.W 0F 38 FC /r)"},
	{Name: "AAND", Summary: "And a general register into memory as an ordered read-modify-write",
		Bytes: []byte{0x00, 0x66, 0x0F, 0x38, 0xFC, 0xC0}, Form: ExtFormAmdGprMem, Feature: ExtFeatureRAOInt,
		Ref: "Intel ISE 319433-062, AAND (66 0F 38 FC /r)"},
	{Name: "AAND", Summary: "And a general register into memory as an ordered read-modify-write",
		Bytes: []byte{0x08, 0x66, 0x0F, 0x38, 0xFC, 0xC0}, Form: ExtFormAmdGprMem, Feature: ExtFeatureRAOInt,
		Ref: "Intel ISE 319433-062, AAND (66 REX.W 0F 38 FC /r)"},
	{Name: "AOR", Summary: "Inclusive-or a general register into memory as an ordered read-modify-write",
		Bytes: []byte{0x00, 0xF2, 0x0F, 0x38, 0xFC, 0xC0}, Form: ExtFormAmdGprMem, Feature: ExtFeatureRAOInt,
		Ref: "Intel ISE 319433-062, AOR (F2 0F 38 FC /r)"},
	{Name: "AOR", Summary: "Inclusive-or a general register into memory as an ordered read-modify-write",
		Bytes: []byte{0x08, 0xF2, 0x0F, 0x38, 0xFC, 0xC0}, Form: ExtFormAmdGprMem, Feature: ExtFeatureRAOInt,
		Ref: "Intel ISE 319433-062, AOR (F2 REX.W 0F 38 FC /r)"},
	{Name: "AXOR", Summary: "Exclusive-or a general register into memory as an ordered read-modify-write",
		Bytes: []byte{0x00, 0xF3, 0x0F, 0x38, 0xFC, 0xC0}, Form: ExtFormAmdGprMem, Feature: ExtFeatureRAOInt,
		Ref: "Intel ISE 319433-062, AXOR (F3 0F 38 FC /r)"},
	{Name: "AXOR", Summary: "Exclusive-or a general register into memory as an ordered read-modify-write",
		Bytes: []byte{0x08, 0xF3, 0x0F, 0x38, 0xFC, 0xC0}, Form: ExtFormAmdGprMem, Feature: ExtFeatureRAOInt,
		Ref: "Intel ISE 319433-062, AXOR (F3 REX.W 0F 38 FC /r)"},

	// The 64-byte moves: MOVDIR64B, the direct store whose source is the
	// m512 memory operand and whose destination register holds the address
	// the store writes, and the ENQCMD pair, the enqueue stores the same
	// shape carries, ENQCMD failing under contention in the flag the manual
	// spells and ENQCMDS its supervisor twin.  The three mnemonics share
	// opcode F8 in 0F38 and split by mandatory prefix, 66 for the direct
	// store, F2 for the enqueue and F3 for its supervisor twin, the split
	// the SDM tables and the local GNU assembler (2.46.1, the oracle, go
	// tool asm knowing none of them, measured 2026-10-18) lay down
	// identically.  No bit of the word names the register's width, so the
	// 64-bit mode the layer serves takes the 64-bit spellings alone, the
	// refusal the GNU assembler makes of the 32-bit names ("invalid register
	// operand size", measured the same day), and the ModR/M mod field never
	// reaches 11: the manual's m512 source is memory or nothing.
	{Name: "MOVDIR64B", Summary: "Move 64 bytes from memory to the address a general register holds, as a direct store",
		Bytes: []byte{0x00, 0x66, 0x0F, 0x38, 0xF8, 0xC0}, Form: ExtFormAmdMemGpr, Feature: ExtFeatureMovdir64B,
		Ref: "Intel SDM Vol. 2A, MOVDIR64B (66 0F 38 F8 /r)"},
	{Name: "ENQCMD", Summary: "Enqueue 64 bytes from memory to the address a general register holds",
		Bytes: []byte{0x00, 0xF2, 0x0F, 0x38, 0xF8, 0xC0}, Form: ExtFormAmdMemGpr, Feature: ExtFeatureEnqcmd,
		Ref: "Intel SDM Vol. 2A, ENQCMD (F2 0F 38 F8 /r)"},
	{Name: "ENQCMDS", Summary: "Enqueue 64 bytes from memory to the address a general register holds, the supervisor form",
		Bytes: []byte{0x00, 0xF3, 0x0F, 0x38, 0xF8, 0xC0}, Form: ExtFormAmdMemGpr, Feature: ExtFeatureEnqcmd,
		Ref: "Intel SDM Vol. 2A, ENQCMDS (F3 0F 38 F8 /r)"},

	// The CMPccXADD family: the compare-and-swap, one mnemonic per condition
	// of the flags word, the sixteen the SETcc spelling names.  The encodings
	// ride the two-byte VEX escape the way the current ISE tables spell
	// them, VEX.NDS.128.66.0F38, the condition in the opcode byte E0-EF in
	// the SETcc order and the W bit splitting the dword row from the qword
	// one; the memory destination is mandatory, the ModR/M mod field the
	// manual's !(11):rrr:bbb shape never lets reach 11, the addend rides
	// VEX.vvvv, the compare value the reg field and the destination the r/m
	// field.  go tool asm knows none of the family (measured 2026-10-18,
	// "unrecognized instruction \"CMPOXADD\"" on go1.27.2) and the local GNU
	// assembler (2.46.1) is the oracle: the golden vectors quote its words
	// byte for byte, all sixteen conditions of both widths among them.
	{Name: "CMPOXADD", Summary: "Compare memory with a register, adding another to it when the overflow flag is set",
		Bytes: []byte{0xC4, 0x02, 0x01, 0xE0, 0xC0}, Form: ExtFormAmdGpr2Mem, Vex: true, Feature: ExtFeatureCmpccXadd,
		Ref: "Intel ISE 319433-062, CMPccXADD (VEX.NDS.128.66.0F38.W0 E0 /r)"},
	{Name: "CMPOXADD", Summary: "Compare memory with a register, adding another to it when the overflow flag is set",
		Bytes: []byte{0xC4, 0x02, 0x81, 0xE0, 0xC0}, Form: ExtFormAmdGpr2Mem, Vex: true, Feature: ExtFeatureCmpccXadd,
		Ref: "Intel ISE 319433-062, CMPccXADD (VEX.NDS.128.66.0F38.W1 E0 /r)"},
	{Name: "CMPNOXADD", Summary: "Compare memory with a register, adding another to it when the overflow flag is clear",
		Bytes: []byte{0xC4, 0x02, 0x01, 0xE1, 0xC0}, Form: ExtFormAmdGpr2Mem, Vex: true, Feature: ExtFeatureCmpccXadd,
		Ref: "Intel ISE 319433-062, CMPccXADD (VEX.NDS.128.66.0F38.W0 E1 /r)"},
	{Name: "CMPNOXADD", Summary: "Compare memory with a register, adding another to it when the overflow flag is clear",
		Bytes: []byte{0xC4, 0x02, 0x81, 0xE1, 0xC0}, Form: ExtFormAmdGpr2Mem, Vex: true, Feature: ExtFeatureCmpccXadd,
		Ref: "Intel ISE 319433-062, CMPccXADD (VEX.NDS.128.66.0F38.W1 E1 /r)"},
	{Name: "CMPBXADD", Summary: "Compare memory with a register, adding another to it when the carry flag is set",
		Bytes: []byte{0xC4, 0x02, 0x01, 0xE2, 0xC0}, Form: ExtFormAmdGpr2Mem, Vex: true, Feature: ExtFeatureCmpccXadd,
		Ref: "Intel ISE 319433-062, CMPccXADD (VEX.NDS.128.66.0F38.W0 E2 /r)"},
	{Name: "CMPBXADD", Summary: "Compare memory with a register, adding another to it when the carry flag is set",
		Bytes: []byte{0xC4, 0x02, 0x81, 0xE2, 0xC0}, Form: ExtFormAmdGpr2Mem, Vex: true, Feature: ExtFeatureCmpccXadd,
		Ref: "Intel ISE 319433-062, CMPccXADD (VEX.NDS.128.66.0F38.W1 E2 /r)"},
	{Name: "CMPAEXADD", Summary: "Compare memory with a register, adding another to it when the carry flag is clear",
		Bytes: []byte{0xC4, 0x02, 0x01, 0xE3, 0xC0}, Form: ExtFormAmdGpr2Mem, Vex: true, Feature: ExtFeatureCmpccXadd,
		Ref: "Intel ISE 319433-062, CMPccXADD (VEX.NDS.128.66.0F38.W0 E3 /r)"},
	{Name: "CMPAEXADD", Summary: "Compare memory with a register, adding another to it when the carry flag is clear",
		Bytes: []byte{0xC4, 0x02, 0x81, 0xE3, 0xC0}, Form: ExtFormAmdGpr2Mem, Vex: true, Feature: ExtFeatureCmpccXadd,
		Ref: "Intel ISE 319433-062, CMPccXADD (VEX.NDS.128.66.0F38.W1 E3 /r)"},
	{Name: "CMPEXADD", Summary: "Compare memory with a register, adding another to it when the zero flag is set",
		Bytes: []byte{0xC4, 0x02, 0x01, 0xE4, 0xC0}, Form: ExtFormAmdGpr2Mem, Vex: true, Feature: ExtFeatureCmpccXadd,
		Ref: "Intel ISE 319433-062, CMPccXADD (VEX.NDS.128.66.0F38.W0 E4 /r)"},
	{Name: "CMPEXADD", Summary: "Compare memory with a register, adding another to it when the zero flag is set",
		Bytes: []byte{0xC4, 0x02, 0x81, 0xE4, 0xC0}, Form: ExtFormAmdGpr2Mem, Vex: true, Feature: ExtFeatureCmpccXadd,
		Ref: "Intel ISE 319433-062, CMPccXADD (VEX.NDS.128.66.0F38.W1 E4 /r)"},
	{Name: "CMPNEXADD", Summary: "Compare memory with a register, adding another to it when the zero flag is clear",
		Bytes: []byte{0xC4, 0x02, 0x01, 0xE5, 0xC0}, Form: ExtFormAmdGpr2Mem, Vex: true, Feature: ExtFeatureCmpccXadd,
		Ref: "Intel ISE 319433-062, CMPccXADD (VEX.NDS.128.66.0F38.W0 E5 /r)"},
	{Name: "CMPNEXADD", Summary: "Compare memory with a register, adding another to it when the zero flag is clear",
		Bytes: []byte{0xC4, 0x02, 0x81, 0xE5, 0xC0}, Form: ExtFormAmdGpr2Mem, Vex: true, Feature: ExtFeatureCmpccXadd,
		Ref: "Intel ISE 319433-062, CMPccXADD (VEX.NDS.128.66.0F38.W1 E5 /r)"},
	{Name: "CMPBEXADD", Summary: "Compare memory with a register, adding another to it when below or equal",
		Bytes: []byte{0xC4, 0x02, 0x01, 0xE6, 0xC0}, Form: ExtFormAmdGpr2Mem, Vex: true, Feature: ExtFeatureCmpccXadd,
		Ref: "Intel ISE 319433-062, CMPccXADD (VEX.NDS.128.66.0F38.W0 E6 /r)"},
	{Name: "CMPBEXADD", Summary: "Compare memory with a register, adding another to it when below or equal",
		Bytes: []byte{0xC4, 0x02, 0x81, 0xE6, 0xC0}, Form: ExtFormAmdGpr2Mem, Vex: true, Feature: ExtFeatureCmpccXadd,
		Ref: "Intel ISE 319433-062, CMPccXADD (VEX.NDS.128.66.0F38.W1 E6 /r)"},
	{Name: "CMPAXADD", Summary: "Compare memory with a register, adding another to it when above",
		Bytes: []byte{0xC4, 0x02, 0x01, 0xE7, 0xC0}, Form: ExtFormAmdGpr2Mem, Vex: true, Feature: ExtFeatureCmpccXadd,
		Ref: "Intel ISE 319433-062, CMPccXADD (VEX.NDS.128.66.0F38.W0 E7 /r)"},
	{Name: "CMPAXADD", Summary: "Compare memory with a register, adding another to it when above",
		Bytes: []byte{0xC4, 0x02, 0x81, 0xE7, 0xC0}, Form: ExtFormAmdGpr2Mem, Vex: true, Feature: ExtFeatureCmpccXadd,
		Ref: "Intel ISE 319433-062, CMPccXADD (VEX.NDS.128.66.0F38.W1 E7 /r)"},
	{Name: "CMPSXADD", Summary: "Compare memory with a register, adding another to it when the sign flag is set",
		Bytes: []byte{0xC4, 0x02, 0x01, 0xE8, 0xC0}, Form: ExtFormAmdGpr2Mem, Vex: true, Feature: ExtFeatureCmpccXadd,
		Ref: "Intel ISE 319433-062, CMPccXADD (VEX.NDS.128.66.0F38.W0 E8 /r)"},
	{Name: "CMPSXADD", Summary: "Compare memory with a register, adding another to it when the sign flag is set",
		Bytes: []byte{0xC4, 0x02, 0x81, 0xE8, 0xC0}, Form: ExtFormAmdGpr2Mem, Vex: true, Feature: ExtFeatureCmpccXadd,
		Ref: "Intel ISE 319433-062, CMPccXADD (VEX.NDS.128.66.0F38.W1 E8 /r)"},
	{Name: "CMPNSXADD", Summary: "Compare memory with a register, adding another to it when the sign flag is clear",
		Bytes: []byte{0xC4, 0x02, 0x01, 0xE9, 0xC0}, Form: ExtFormAmdGpr2Mem, Vex: true, Feature: ExtFeatureCmpccXadd,
		Ref: "Intel ISE 319433-062, CMPccXADD (VEX.NDS.128.66.0F38.W0 E9 /r)"},
	{Name: "CMPNSXADD", Summary: "Compare memory with a register, adding another to it when the sign flag is clear",
		Bytes: []byte{0xC4, 0x02, 0x81, 0xE9, 0xC0}, Form: ExtFormAmdGpr2Mem, Vex: true, Feature: ExtFeatureCmpccXadd,
		Ref: "Intel ISE 319433-062, CMPccXADD (VEX.NDS.128.66.0F38.W1 E9 /r)"},
	{Name: "CMPPXADD", Summary: "Compare memory with a register, adding another to it when the parity flag is set",
		Bytes: []byte{0xC4, 0x02, 0x01, 0xEA, 0xC0}, Form: ExtFormAmdGpr2Mem, Vex: true, Feature: ExtFeatureCmpccXadd,
		Ref: "Intel ISE 319433-062, CMPccXADD (VEX.NDS.128.66.0F38.W0 EA /r)"},
	{Name: "CMPPXADD", Summary: "Compare memory with a register, adding another to it when the parity flag is set",
		Bytes: []byte{0xC4, 0x02, 0x81, 0xEA, 0xC0}, Form: ExtFormAmdGpr2Mem, Vex: true, Feature: ExtFeatureCmpccXadd,
		Ref: "Intel ISE 319433-062, CMPccXADD (VEX.NDS.128.66.0F38.W1 EA /r)"},
	{Name: "CMPNPXADD", Summary: "Compare memory with a register, adding another to it when the parity flag is clear",
		Bytes: []byte{0xC4, 0x02, 0x01, 0xEB, 0xC0}, Form: ExtFormAmdGpr2Mem, Vex: true, Feature: ExtFeatureCmpccXadd,
		Ref: "Intel ISE 319433-062, CMPccXADD (VEX.NDS.128.66.0F38.W0 EB /r)"},
	{Name: "CMPNPXADD", Summary: "Compare memory with a register, adding another to it when the parity flag is clear",
		Bytes: []byte{0xC4, 0x02, 0x81, 0xEB, 0xC0}, Form: ExtFormAmdGpr2Mem, Vex: true, Feature: ExtFeatureCmpccXadd,
		Ref: "Intel ISE 319433-062, CMPccXADD (VEX.NDS.128.66.0F38.W1 EB /r)"},
	{Name: "CMPLXADD", Summary: "Compare memory with a register, adding another to it when less",
		Bytes: []byte{0xC4, 0x02, 0x01, 0xEC, 0xC0}, Form: ExtFormAmdGpr2Mem, Vex: true, Feature: ExtFeatureCmpccXadd,
		Ref: "Intel ISE 319433-062, CMPccXADD (VEX.NDS.128.66.0F38.W0 EC /r)"},
	{Name: "CMPLXADD", Summary: "Compare memory with a register, adding another to it when less",
		Bytes: []byte{0xC4, 0x02, 0x81, 0xEC, 0xC0}, Form: ExtFormAmdGpr2Mem, Vex: true, Feature: ExtFeatureCmpccXadd,
		Ref: "Intel ISE 319433-062, CMPccXADD (VEX.NDS.128.66.0F38.W1 EC /r)"},
	{Name: "CMPGEXADD", Summary: "Compare memory with a register, adding another to it when greater or equal",
		Bytes: []byte{0xC4, 0x02, 0x01, 0xED, 0xC0}, Form: ExtFormAmdGpr2Mem, Vex: true, Feature: ExtFeatureCmpccXadd,
		Ref: "Intel ISE 319433-062, CMPccXADD (VEX.NDS.128.66.0F38.W0 ED /r)"},
	{Name: "CMPGEXADD", Summary: "Compare memory with a register, adding another to it when greater or equal",
		Bytes: []byte{0xC4, 0x02, 0x81, 0xED, 0xC0}, Form: ExtFormAmdGpr2Mem, Vex: true, Feature: ExtFeatureCmpccXadd,
		Ref: "Intel ISE 319433-062, CMPccXADD (VEX.NDS.128.66.0F38.W1 ED /r)"},
	{Name: "CMPLEXADD", Summary: "Compare memory with a register, adding another to it when less or equal",
		Bytes: []byte{0xC4, 0x02, 0x01, 0xEE, 0xC0}, Form: ExtFormAmdGpr2Mem, Vex: true, Feature: ExtFeatureCmpccXadd,
		Ref: "Intel ISE 319433-062, CMPccXADD (VEX.NDS.128.66.0F38.W0 EE /r)"},
	{Name: "CMPLEXADD", Summary: "Compare memory with a register, adding another to it when less or equal",
		Bytes: []byte{0xC4, 0x02, 0x81, 0xEE, 0xC0}, Form: ExtFormAmdGpr2Mem, Vex: true, Feature: ExtFeatureCmpccXadd,
		Ref: "Intel ISE 319433-062, CMPccXADD (VEX.NDS.128.66.0F38.W1 EE /r)"},
	{Name: "CMPGXADD", Summary: "Compare memory with a register, adding another to it when greater",
		Bytes: []byte{0xC4, 0x02, 0x01, 0xEF, 0xC0}, Form: ExtFormAmdGpr2Mem, Vex: true, Feature: ExtFeatureCmpccXadd,
		Ref: "Intel ISE 319433-062, CMPccXADD (VEX.NDS.128.66.0F38.W0 EF /r)"},
	{Name: "CMPGXADD", Summary: "Compare memory with a register, adding another to it when greater",
		Bytes: []byte{0xC4, 0x02, 0x81, 0xEF, 0xC0}, Form: ExtFormAmdGpr2Mem, Vex: true, Feature: ExtFeatureCmpccXadd,
		Ref: "Intel ISE 319433-062, CMPccXADD (VEX.NDS.128.66.0F38.W1 EF /r)"},

	// The system and control families, the zero-operand set the toolchain
	// has no row for: SERIALIZE and WBNOINVD beside it, the UINTR
	// register-state quartet CLUI, STUI, TESTUI and UIRET over the 0F 01
	// map, and the MSR pair WRMSRNS and WRMSRLIST.  Every word is whole, a
	// fixed byte sequence with no operand the encoder fills: the 0F 01
	// families spell their ModR/M as the fixed byte the mnemonic names, E8
	// the SERIALIZE row 0F 01 /5 carries and EE through EF the UINTR
	// quartet, C6 the /6 slash the MSR words share, the one bare as
	// WRMSRNS, its F3 sibling as WRMSRLIST and its F2 sibling as the
	// RDMSRLIST read; WBNOINVD prefixes F3 over the WBINVD opcode 09.  The
	// words are privileged and CPL0-only, which assembly does not gate (the
	// Feature field stays metadata, the toolchain's own rule), and a REX
	// prefix extends nothing on them.  The local GNU assembler (2.46.1) is
	// the oracle: every row's bytes below are quoted from it, and it refuses
	// an operand on the lot ("number of operands mismatch for `serialize'",
	// measured 2026-10-18); go tool asm knows none of the mnemonics
	// ("unrecognized instruction \"SERIALIZE\"", measured the same day on
	// go1.27.2), which is the layer's reason to exist.
	{Name: "SERIALIZE", Summary: "Serialise the pipeline, completing every prior instruction before the next one executes",
		Bytes: []byte{0x0F, 0x01, 0xE8}, Form: ExtFormAmdNone, Feature: ExtFeatureSerialize,
		Ref: "Intel SDM Vol. 2B, SERIALIZE (NP.0F.01 E8)"},
	{Name: "WBNOINVD", Summary: "Write back modified cache lines to memory without invalidating the internal caches",
		Bytes: []byte{0xF3, 0x0F, 0x09}, Form: ExtFormAmdNone, Feature: ExtFeatureWBNOINVD,
		Ref: "Intel SDM Vol. 2D, WBNOINVD (F3.0F.09)"},
	{Name: "CLUI", Summary: "Clear the user-interrupt flag UIF",
		Bytes: []byte{0xF3, 0x0F, 0x01, 0xEE}, Form: ExtFormAmdNone, Feature: ExtFeatureUINTR,
		Ref: "Intel SDM Vol. 2B, CLUI (F3.0F.01 EE)"},
	{Name: "STUI", Summary: "Set the user-interrupt flag UIF",
		Bytes: []byte{0xF3, 0x0F, 0x01, 0xEF}, Form: ExtFormAmdNone, Feature: ExtFeatureUINTR,
		Ref: "Intel SDM Vol. 2B, STUI (F3.0F.01 EF)"},
	{Name: "TESTUI", Summary: "Test the user-interrupt flag UIF into ZF",
		Bytes: []byte{0xF3, 0x0F, 0x01, 0xED}, Form: ExtFormAmdNone, Feature: ExtFeatureUINTR,
		Ref: "Intel SDM Vol. 2B, TESTUI (F3.0F.01 ED)"},
	{Name: "UIRET", Summary: "Return from a user-interrupt handler",
		Bytes: []byte{0xF3, 0x0F, 0x01, 0xEC}, Form: ExtFormAmdNone, Feature: ExtFeatureUINTR,
		Ref: "Intel SDM Vol. 2B, UIRET (F3.0F.01 EC)"},
	{Name: "WRMSRNS", Summary: "Write a model-specific register without serialising",
		Bytes: []byte{0x0F, 0x01, 0xC6}, Form: ExtFormAmdNone, Feature: ExtFeatureMSRNS,
		Ref: "Intel SDM Vol. 2B, WRMSRNS (NP.0F.01 C6)"},
	{Name: "RDMSRLIST", Summary: "Read the list of model-specific registers the RSI address table names under the RCX bitmask into the RDI data table",
		Bytes: []byte{0xF2, 0x0F, 0x01, 0xC6}, Form: ExtFormAmdNone, Feature: ExtFeatureMSRList,
		Ref: "Intel SDM Vol. 2D, RDMSRLIST (F2.0F.01 C6)"},
	{Name: "WRMSRLIST", Summary: "Write the list of model-specific registers the RSI address table and RDI data table name under the RCX bitmask",
		Bytes: []byte{0xF3, 0x0F, 0x01, 0xC6}, Form: ExtFormAmdNone, Feature: ExtFeatureMSRList,
		Ref: "Intel SDM Vol. 2D, WRMSRLIST (F3.0F.01 C6)"},

	// The rest of the zero-operand system and control words on the 0F 01
	// map, from both vendors, as GNU as 2.46.1 lays them: the SGX enclave
	// entrances (ENCLS and ENCLU; the assembler's third entrance ENCLV
	// measures 0f 01 c0 but the public manuals carry no entry to name it,
	// so it stays unregistered), the Intel VMX guest trio (VMCALL, VMLAUNCH,
	// VMRESUME), the AMD SVM state set (VMLOAD, VMSAVE, CLGI, STGI and the
	// measured-boot SKINIT), and the single-purpose host words RDPRU,
	// CLZERO, MCOMMIT, the INVLPGB/TLBSYNC invalidation pair and the SNP
	// resource-management trio PVALIDATE, RMPADJUST, RMPQUERY.  Every word
	// is fixed, its ModR/M byte the manual's own literal, and go tool asm
	// knows none of the mnemonics ("unrecognized instruction \"ENCLS\"",
	// "unrecognized instruction \"CLZERO\"" and kin, measured 2026-10-28 on
	// go1.27.3, all nineteen refused).  The assembler takes an implicit-
	// register spelling of VMLOAD, VMSAVE, CLZERO, SKINIT, PVALIDATE and
	// RMPADJUST (vmload %rax, skinit %eax), which lays the same fixed word
	// as the bare statement (measured the same day); the layer takes the
	// bare form alone and refuses the operands the word carries no field
	// for, as the SERIALIZE precedent does.  The privileged execution and
	// the CPUID gating are the hardware's, not the assembler's: the
	// Feature field stays metadata the same rule that let WRMSRNS and LKGS
	// through.
	{Name: "ENCLS", Summary: "Enter the SGX leaf function the EAX register names, the call side",
		Bytes: []byte{0x0F, 0x01, 0xCF}, Form: ExtFormAmdNone, Feature: ExtFeatureSGX,
		Ref: "Intel SDM Vol. 2A, ENCLS (0F 01 CF)"},
	{Name: "ENCLU", Summary: "Enter the SGX leaf function the EAX register names, the return side",
		Bytes: []byte{0x0F, 0x01, 0xD7}, Form: ExtFormAmdNone, Feature: ExtFeatureSGX,
		Ref: "Intel SDM Vol. 2A, ENCLU (0F 01 D7)"},
	{Name: "VMCALL", Summary: "Call the hypervisor from a guest, sharing the registers the manual names",
		Bytes: []byte{0x0F, 0x01, 0xC1}, Form: ExtFormAmdNone, Feature: ExtFeatureVMX,
		Ref: "Intel SDM Vol. 2C, VMCALL (0F 01 C1)"},
	{Name: "VMLAUNCH", Summary: "Launch the virtual machine the current VMCS names",
		Bytes: []byte{0x0F, 0x01, 0xC2}, Form: ExtFormAmdNone, Feature: ExtFeatureVMX,
		Ref: "Intel SDM Vol. 2C, VMLAUNCH (0F 01 C2)"},
	{Name: "VMRESUME", Summary: "Resume the virtual machine the current VMCS names",
		Bytes: []byte{0x0F, 0x01, 0xC3}, Form: ExtFormAmdNone, Feature: ExtFeatureVMX,
		Ref: "Intel SDM Vol. 2C, VMRESUME (0F 01 C3)"},
	{Name: "VMLOAD", Summary: "Load the hidden SVM state from the page the address names",
		Bytes: []byte{0x0F, 0x01, 0xDA}, Form: ExtFormAmdNone, Feature: ExtFeatureSVM,
		Ref: "AMD64 APM Vol. 2, VMLOAD (0F 01 DA)"},
	{Name: "VMSAVE", Summary: "Save the hidden SVM state to the page the address names",
		Bytes: []byte{0x0F, 0x01, 0xDB}, Form: ExtFormAmdNone, Feature: ExtFeatureSVM,
		Ref: "AMD64 APM Vol. 2, VMSAVE (0F 01 DB)"},
	{Name: "CLGI", Summary: "Clear the global interrupt flag of SVM guest operation",
		Bytes: []byte{0x0F, 0x01, 0xDD}, Form: ExtFormAmdNone, Feature: ExtFeatureSVM,
		Ref: "AMD64 APM Vol. 2, CLGI (0F 01 DD)"},
	{Name: "STGI", Summary: "Set the global interrupt flag of SVM guest operation",
		Bytes: []byte{0x0F, 0x01, 0xDC}, Form: ExtFormAmdNone, Feature: ExtFeatureSVM,
		Ref: "AMD64 APM Vol. 2, STGI (0F 01 DC)"},
	{Name: "SKINIT", Summary: "Load and start the measured boot code at the security state the registers name",
		Bytes: []byte{0x0F, 0x01, 0xDE}, Form: ExtFormAmdNone, Feature: ExtFeatureSVM,
		Ref: "AMD64 APM Vol. 2, SKINIT (0F 01 DE)"},
	{Name: "RDPRU", Summary: "Read the PL0 MMIO registers into the pair EDX:EAX",
		Bytes: []byte{0x0F, 0x01, 0xFD}, Form: ExtFormAmdNone, Feature: ExtFeatureRDPRU,
		Ref: "AMD64 APM Vol. 2, RDPRU (0F 01 FD)"},
	{Name: "CLZERO", Summary: "Zero the cache line the addressed line belongs to, writing nothing back",
		Bytes: []byte{0x0F, 0x01, 0xFC}, Form: ExtFormAmdNone, Feature: ExtFeatureCLZERO,
		Ref: "AMD64 APM, CLZERO (0F 01 FC)"},
	{Name: "MCOMMIT", Summary: "Commit the prior stores to the memory range the selection names",
		Bytes: []byte{0xF3, 0x0F, 0x01, 0xFA}, Form: ExtFormAmdNone, Feature: ExtFeatureMCommit,
		Ref: "AMD64 APM Vol. 2, MCOMMIT (F3 0F 01 FA)"},
	{Name: "INVLPGB", Summary: "Invalidate the global TLB entries the address-space identifiers name",
		Bytes: []byte{0x0F, 0x01, 0xFE}, Form: ExtFormAmdNone, Feature: ExtFeatureInvlpgb,
		Ref: "AMD64 APM Vol. 2, INVLPGB (0F 01 FE)"},
	{Name: "TLBSYNC", Summary: "Wait until the prior INVLPGB invalidations have taken effect",
		Bytes: []byte{0x0F, 0x01, 0xFF}, Form: ExtFormAmdNone, Feature: ExtFeatureInvlpgb,
		Ref: "AMD64 APM Vol. 2, TLBSYNC (0F 01 FF)"},
	{Name: "PVALIDATE", Summary: "Validate or invalidate the RMP entry of the page the registers name",
		Bytes: []byte{0xF2, 0x0F, 0x01, 0xFF}, Form: ExtFormAmdNone, Feature: ExtFeatureSNP,
		Ref: "AMD64 APM Vol. 2, PVALIDATE (F2 0F 01 FF)"},
	{Name: "RMPADJUST", Summary: "Adjust the permissions of the RMP entry the registers name",
		Bytes: []byte{0xF3, 0x0F, 0x01, 0xFE}, Form: ExtFormAmdNone, Feature: ExtFeatureSNP,
		Ref: "AMD64 APM Vol. 2, RMPADJUST (F3 0F 01 FE)"},
	{Name: "RMPQUERY", Summary: "Query the RMP entry of the page the registers name",
		Bytes: []byte{0xF3, 0x0F, 0x01, 0xFD}, Form: ExtFormAmdNone, Feature: ExtFeatureSNP,
		Ref: "AMD64 APM Vol. 2, RMPQUERY (F3 0F 01 FD)"},

	// LKGS, the operand-bearing control word of the set: the load of the GS
	// descriptor's base, limit and attributes from a 16-bit source, F2 over
	// the LLDT-family opcode 00 with the /6 reg field fixed.  The register
	// form takes the 16-bit spellings alone (AX through R15W): the word
	// reads exactly sixteen bits, so the 32-bit and 64-bit spellings of the
	// same register refuse, and the local GNU assembler lays all three
	// spellings down identically (lkgs %ax, lkgs %eax and lkgs %rax one
	// word, measured 2026-10-18 on as 2.46.1), the sixteen-bit spelling the
	// manual itself carries being the one the layer takes.  The m16 memory
	// form rides the r/m field with the classic disp8 and disp32 choices,
	// no compressed displacement on a legacy word, the SIB byte RSP and
	// R12 demand and REX.B extending the register and the base into 8-15.
	// Every golden vector below quotes the GNU assembler's word byte for
	// byte; go tool asm refuses the mnemonic ("unrecognized instruction
	// \"LKGS\"", measured the same day).
	{Name: "LKGS", Summary: "Load the GS descriptor's base, limit and attributes from a 16-bit register or memory",
		Bytes: []byte{0xF2, 0x0F, 0x00, 0xF0}, Form: ExtFormAmdRm16, Mem: 1, Feature: ExtFeatureLKGS,
		Ref: "Intel SDM Vol. 2B, LKGS (F2.0F.00 /6)"},

	// SENDUIPI, the UINTR send word: the dispatch of a user inter-processor
	// interrupt to the target whose UPID table entry the register names,
	// F3 over the 0F C7 /6 shape the RNG family shares.  The register form
	// takes the 64-bit spellings alone (RCX through R15), the exact split
	// the local GNU assembler draws (senduipi %rcx accepted, senduipi %ecx
	// refused with "operand size mismatch" and the memory form with
	// "operand type mismatch", measured 2026-10-18 on as 2.46.1): the word
	// names a table index the full register carries.  REX.B extends the
	// register into 8-15 and the golden vectors quote the GNU assembler's
	// words byte for byte; go tool asm refuses the mnemonic (measured the
	// same day).
	{Name: "SENDUIPI", Summary: "Send a user inter-processor interrupt to the target the register names",
		Bytes: []byte{0xF3, 0x0F, 0xC7, 0xF0}, Form: ExtFormAmdRm64, Feature: ExtFeatureUINTR,
		Ref: "Intel SDM Vol. 2B, SENDUIPI (F3.0F.C7 /6)"},

	// PREFETCHIT0 and PREFETCHIT1, the instruction-stream prefetch hints
	// over the 0F 18 map the register-form hint NOPs share: the /7 and /6
	// reg fields split the pair, one m8 memory operand in the r/m field and
	// no register form (the GNU assembler refuses it, "operand type
	// mismatch for `prefetchit0'", measured 2026-10-18 on as 2.46.1).  The
	// SDM defines the RIP-relative m8 as the operand the manual itself
	// names, the spelling 8(IP) the layer encodes as mod 00, r/m 101 with
	// the forced disp32 (the word the GNU assembler lays down, measured
	// 2026-10-21); every other memory shape it reads the GNU assembler lays
	// down with a warning ("only supports RIP-relative address", measured
	// 2026-10-18), whose bytes the layer pins below, the classic
	// displacement choices over the plain disp8 and disp32, the SIB byte
	// RSP and R12 demand and REX.B and REX.X extending the base and the
	// index into 8-15.  go tool asm refuses both mnemonics (measured the
	// same day); every golden vector quotes the GNU assembler's word byte
	// for byte.
	{Name: "PREFETCHIT0", Summary: "Prefetch the addressed cache line into the first-level data cache, T0 hint",
		Bytes: []byte{0x0F, 0x18, 0x38}, Form: ExtFormAmdMem8, Feature: ExtFeaturePrefetchIT,
		Ref: "Intel SDM Vol. 2B, PREFETCHIT0 (NP.0F.18 /7)"},
	{Name: "PREFETCHIT1", Summary: "Prefetch the addressed cache line into the first-level data cache, T1 hint",
		Bytes: []byte{0x0F, 0x18, 0x30}, Form: ExtFormAmdMem8, Feature: ExtFeaturePrefetchIT,
		Ref: "Intel SDM Vol. 2B, PREFETCHIT1 (NP.0F.18 /6)"},

	// The CET shadow stack, the control-flow-enforcement words of the legacy
	// set: the two zero-operand saves (SAVEPREVSSP, SETSSBSY), the register-
	// only pointer moves demanding REX.W (INCSSPQ, RDSSPQ), the memory-only
	// busy-bit pair (RSTORSSP, CLRSSBSY) and the four direct shadow-stack
	// writes with the register as the stored value (WRSSD, WRSSQ and the
	// user-space WRUSSD, WRUSSQ twins over the 66 prefix).  The local GNU
	// assembler (2.46.1) is the oracle and lays every row's word; go tool
	// asm knows none of the ten mnemonics ("unrecognized instruction
	// \"INCSSPQ\"", "unrecognized instruction \"RSTORSSP\"" and kin,
	// measured 2026-10-28 on go1.27.3).  The splits it draws, measured the
	// same day on as 2.46.1 and pinned by the refusals beside the golden
	// words: the pointer moves take the register alone (incsspq (%rax) and
	// rdsspq (%rcx) refuse "operand type mismatch"), the busy-bit pair the
	// memory alone (rstorssp %rax and clrssbsy %rax refuse the same way,
	// and both take the RIP-relative spelling without the prefetch hints'
	// warning), and the writes the register then the memory, the width the
	// mnemonic names (wrssd %eax,(%rbx) accepted, the reversed operand
	// list and a register in the memory position refused).  The row words
	// demand the width their mnemonic names: the q forms ride REX.W, the
	// d forms withhold it.  The dword
	// spellings of the pointer pair, INCSSPD and RDSSPD, are assembler
	// words too (f3 0f ae e8 and f3 0f 1e c9, measured the same day,
	// 64-bit spellings refused "operand size mismatch") but no amd64 form
	// takes one 32-bit register in the r/m field, so they stay
	// unregistered until one does.  ENDBR64, the IBT landing pad the family
	// comment often travels with, is no extension: the toolchain's own
	// table lays its word.
	{Name: "INCSSPQ", Summary: "Increment the shadow-stack pointer by the value a 64-bit register holds",
		Bytes: []byte{0x08, 0xF3, 0x0F, 0xAE, 0xE8}, Form: ExtFormAmdRm64, Feature: ExtFeatureCET,
		Ref: "Intel SDM Vol. 2A, INCSSPD/INCSSPQ (REX.W + F3 0F AE /5)"},
	{Name: "RDSSPQ", Summary: "Read the shadow-stack pointer into a 64-bit register",
		Bytes: []byte{0x08, 0xF3, 0x0F, 0x1E, 0xC8}, Form: ExtFormAmdRm64, Feature: ExtFeatureCET,
		Ref: "Intel SDM Vol. 2B, RDSSPD/RDSSPQ (REX.W + F3 0F 1E /1)"},
	{Name: "SAVEPREVSSP", Summary: "Save the previous shadow-stack pointer onto the shadow stack",
		Bytes: []byte{0xF3, 0x0F, 0x01, 0xEA}, Form: ExtFormAmdNone, Feature: ExtFeatureCET,
		Ref: "Intel SDM Vol. 2B, SAVEPREVSSP (F3 0F 01 EA)"},
	{Name: "RSTORSSP", Summary: "Restore the shadow-stack pointer from the token an m64 source holds",
		Bytes: []byte{0xF3, 0x0F, 0x01, 0x28}, Form: ExtFormAmdMem8, Feature: ExtFeatureCET,
		Ref: "Intel SDM Vol. 2B, RSTORSSP (F3 0F 01 /5)"},
	{Name: "SETSSBSY", Summary: "Set the shadow-stack busy token, blocking shadow-stack faults",
		Bytes: []byte{0xF3, 0x0F, 0x01, 0xE8}, Form: ExtFormAmdNone, Feature: ExtFeatureCET,
		Ref: "Intel SDM Vol. 2B, SETSSBSY (F3 0F 01 E8)"},
	{Name: "CLRSSBSY", Summary: "Clear the shadow-stack busy token held by an m64 destination",
		Bytes: []byte{0xF3, 0x0F, 0xAE, 0x30}, Form: ExtFormAmdMem8, Feature: ExtFeatureCET,
		Ref: "Intel SDM Vol. 2A, CLRSSBSY (F3 0F AE /6)"},
	{Name: "WRSSD", Summary: "Write a doubleword register to the shadow stack in memory",
		Bytes: []byte{0x00, 0x00, 0x0F, 0x38, 0xF6, 0xC0}, Form: ExtFormAmdGprMem, Feature: ExtFeatureCET,
		Ref: "Intel SDM Vol. 2B, WRSSD/WRSSQ (0F 38 F6 /r)"},
	{Name: "WRSSQ", Summary: "Write a quadword register to the shadow stack in memory",
		Bytes: []byte{0x08, 0x00, 0x0F, 0x38, 0xF6, 0xC0}, Form: ExtFormAmdGprMem, Feature: ExtFeatureCET,
		Ref: "Intel SDM Vol. 2B, WRSSD/WRSSQ (REX.W + 0F 38 F6 /r)"},
	{Name: "WRUSSD", Summary: "Write a doubleword register to a user-space shadow stack in memory",
		Bytes: []byte{0x00, 0x66, 0x0F, 0x38, 0xF5, 0xC0}, Form: ExtFormAmdGprMem, Feature: ExtFeatureCET,
		Ref: "Intel SDM Vol. 2B, WRUSSD/WRUSSQ (66 0F 38 F5 /r)"},
	{Name: "WRUSSQ", Summary: "Write a quadword register to a user-space shadow stack in memory",
		Bytes: []byte{0x08, 0x66, 0x0F, 0x38, 0xF5, 0xC0}, Form: ExtFormAmdGprMem, Feature: ExtFeatureCET,
		Ref: "Intel SDM Vol. 2B, WRUSSD/WRUSSQ (66 REX.W + 0F 38 F5 /r)"},

	// The APX spellings of the same four shadow-stack writes, EVEX map 4
	// words reaching the general registers 16 through 31 and addressing
	// through high bases and indices on the B bar prime and byte-two bits.
	// The GNU assembler is the oracle (measured 2026-10-29 on as 2.46.1,
	// -march=corei7+shstk+apx_f); go tool asm knows neither escape of the
	// family.  As the assembler prefers the legacy word whenever the
	// operands fit it, so the table order above lays: these rows encode
	// only what the legacy rows refuse.  The d rows withhold EVEX.W, the
	// q rows demand it; the WRUSS pair carries the 66 mandatory prefix in
	// the pp field where WRSS withholds it.  The high-register base or
	// index, the RIP-relative form and the SIB shapes all encode as the
	// classic words spell them, the displacement unscaled: the words GNU
	// as lays for the spellings the golden vectors below quote.
	{Name: "WRSSD", Summary: "Write a doubleword register to the shadow stack, the APX EVEX spelling",
		Bytes: []byte{0x62, 0x04, 0x04, 0x00, 0x66, 0xC0}, Form: ExtFormAmdEvexGprMem, Feature: ExtFeatureCET,
		Ref: "Intel SDM Vol. 2B, WRSSD (EVEX map 4.0F38.W0 66 /r), APX extended"},
	{Name: "WRSSQ", Summary: "Write a quadword register to the shadow stack, the APX EVEX spelling",
		Bytes: []byte{0x62, 0x04, 0x84, 0x00, 0x66, 0xC0}, Form: ExtFormAmdEvexGprMem, Feature: ExtFeatureCET,
		Ref: "Intel SDM Vol. 2B, WRSSQ (EVEX map 4.0F38.W1 66 /r), APX extended"},
	{Name: "WRUSSD", Summary: "Write a doubleword register to a user-space shadow stack, the APX EVEX spelling",
		Bytes: []byte{0x62, 0x04, 0x05, 0x00, 0x65, 0xC0}, Form: ExtFormAmdEvexGprMem, Feature: ExtFeatureCET,
		Ref: "Intel SDM Vol. 2B, WRUSSD (EVEX map 4.66.0F38.W0 65 /r), APX extended"},
	{Name: "WRUSSQ", Summary: "Write a quadword register to a user-space shadow stack, the APX EVEX spelling",
		Bytes: []byte{0x62, 0x04, 0x85, 0x00, 0x65, 0xC0}, Form: ExtFormAmdEvexGprMem, Feature: ExtFeatureCET,
		Ref: "Intel SDM Vol. 2B, WRUSSQ (EVEX map 4.66.0F38.W1 65 /r), APX extended"},

	// The APX status-flags suppression: the .NF spellings of the integer
	// arithmetic the census kernel carries, EVEX.NF laid in the map 4 word
	// while the instruction reads the flags it no longer writes.  The
	// doubleword rows withhold EVEX.W, the quadword rows demand it; the map
	// sits at byte one's low three bits, the reserved X bar prime at byte
	// two's bit two, the idle V bar prime at byte three's bit three, the
	// same reading the WRSS family lays.  The words measure against GNU as
	// 2.46.1 (measured 2026-10-31, --64): the two-operand arithmetic keeps
	// the legacy direction split (01 reads the source in the ModR/M reg
	// field, 03 reads it in the r/m field beside a register destination),
	// the immediate splits imm8 and imm32 at the fold the assembler reads,
	// INC rides F7 /0 with the operand in the r/m field, LZCNT rides F5 with
	// the destination in the reg field, and the three-operand form places
	// the new data destination in EVEX.vvvv under EVEX.ND.  The unsuffixed
	// statement never resolves here: the family requires the suppression,
	// and a row declines it absent, leaving the legacy words to the scalar
	// paths and the plain NDD forms to their own later wiring.  binutils
	// measures the refusals beside the acceptances: {nf} on adc, sbb, cmp,
	// test and not answers "unsupported for" each, the oracle's sentence
	// for the flag-source and no-destination classes, and gasm declines
	// them by never registering their rows.
	{Name: "ADDL", Summary: "Add a doubleword source into a doubleword r/m destination without touching the flags",
		Bytes: []byte{0x62, 0x04, 0x04, 0x00, 0x01, 0xC0}, Form: ExtFormAmdApxSrcRm, Feature: ExtFeatureAPX,
		Ref: "Intel APX, ADD (EVEX.map4.ND0.NF.W0 01 /r); measured 2026-10-31 on GNU as 2.46.1"},
	{Name: "ADDL", Summary: "Add a doubleword memory source into a doubleword register destination without touching the flags",
		Bytes: []byte{0x62, 0x04, 0x04, 0x00, 0x03, 0xC0}, Form: ExtFormAmdApxRmDest, Feature: ExtFeatureAPX,
		Ref: "Intel APX, ADD (EVEX.map4.ND0.NF.W0 03 /r); measured 2026-10-31 on GNU as 2.46.1"},
	{Name: "ADDL", Summary: "Add an imm8 doubleword into an r/m destination without touching the flags",
		Bytes: []byte{0x62, 0x04, 0x04, 0x00, 0x83, 0xC0}, Form: ExtFormAmdApxImmRm, Feature: ExtFeatureAPX,
		Ref: "Intel APX, ADD (EVEX.map4.ND0.NF.W0 83 /0 ib); measured 2026-10-31 on GNU as 2.46.1"},
	{Name: "ADDL", Summary: "Add an imm32 doubleword into an r/m destination without touching the flags",
		Bytes: []byte{0x62, 0x04, 0x04, 0x00, 0x81, 0xC0}, Form: ExtFormAmdApxImmRm, Feature: ExtFeatureAPX,
		Ref: "Intel APX, ADD (EVEX.map4.ND0.NF.W0 81 /0 id); measured 2026-10-31 on GNU as 2.46.1"},
	{Name: "ADDL", Summary: "Add two doubleword sources into a doubleword vvvv destination without touching the flags",
		Bytes: []byte{0x62, 0x04, 0x04, 0x00, 0x01, 0xC0}, Form: ExtFormAmdApxVvvvDest, Feature: ExtFeatureAPX,
		Ref: "Intel APX, ADD (EVEX.map4.ND1.NF.W0 01 /r); measured 2026-10-31 on GNU as 2.46.1"},
	{Name: "ADDQ", Summary: "Add a quadword source into a quadword r/m destination without touching the flags",
		Bytes: []byte{0x62, 0x04, 0x84, 0x00, 0x01, 0xC0}, Form: ExtFormAmdApxSrcRm, Feature: ExtFeatureAPX,
		Ref: "Intel APX, ADD (EVEX.map4.ND0.NF.W1 01 /r); measured 2026-10-31 on GNU as 2.46.1"},
	{Name: "ADDQ", Summary: "Add a quadword memory source into a quadword register destination without touching the flags",
		Bytes: []byte{0x62, 0x04, 0x84, 0x00, 0x03, 0xC0}, Form: ExtFormAmdApxRmDest, Feature: ExtFeatureAPX,
		Ref: "Intel APX, ADD (EVEX.map4.ND0.NF.W1 03 /r); measured 2026-10-31 on GNU as 2.46.1"},
	{Name: "ADDQ", Summary: "Add an imm8 quadword into an r/m destination without touching the flags",
		Bytes: []byte{0x62, 0x04, 0x84, 0x00, 0x83, 0xC0}, Form: ExtFormAmdApxImmRm, Feature: ExtFeatureAPX,
		Ref: "Intel APX, ADD (EVEX.map4.ND0.NF.W1 83 /0 ib); measured 2026-10-31 on GNU as 2.46.1"},
	{Name: "ADDQ", Summary: "Add an imm32 quadword into an r/m destination without touching the flags",
		Bytes: []byte{0x62, 0x04, 0x84, 0x00, 0x81, 0xC0}, Form: ExtFormAmdApxImmRm, Feature: ExtFeatureAPX,
		Ref: "Intel APX, ADD (EVEX.map4.ND0.NF.W1 81 /0 id); measured 2026-10-31 on GNU as 2.46.1"},
	{Name: "ADDQ", Summary: "Add two quadword sources into a quadword vvvv destination without touching the flags",
		Bytes: []byte{0x62, 0x04, 0x84, 0x00, 0x01, 0xC0}, Form: ExtFormAmdApxVvvvDest, Feature: ExtFeatureAPX,
		Ref: "Intel APX, ADD (EVEX.map4.ND1.NF.W1 01 /r); measured 2026-10-31 on GNU as 2.46.1"},
	{Name: "INCL", Summary: "Increment a doubleword r/m operand without touching the flags",
		Bytes: []byte{0x62, 0x04, 0x04, 0x00, 0xFF, 0xC0}, Form: ExtFormAmdApxRm, Feature: ExtFeatureAPX,
		Ref: "Intel APX, INC (EVEX.map4.ND0.NF.W0 FF /0); measured 2026-10-31 on GNU as 2.46.1"},
	{Name: "INCQ", Summary: "Increment a quadword r/m operand without touching the flags",
		Bytes: []byte{0x62, 0x04, 0x84, 0x00, 0xFF, 0xC0}, Form: ExtFormAmdApxRm, Feature: ExtFeatureAPX,
		Ref: "Intel APX, INC (EVEX.map4.ND0.NF.W1 FF /0); measured 2026-10-31 on GNU as 2.46.1"},
	{Name: "LZCNTL", Summary: "Count leading zeroes of a doubleword without touching the flags",
		Bytes: []byte{0x62, 0x04, 0x04, 0x00, 0xF5, 0xC0}, Form: ExtFormAmdApxRmDest, Feature: ExtFeatureAPX,
		Ref: "Intel APX, LZCNT (EVEX.map4.ND0.NF.W0 F5 /r); measured 2026-10-31 on GNU as 2.46.1"},
	{Name: "LZCNTQ", Summary: "Count leading zeroes of a quadword without touching the flags",
		Bytes: []byte{0x62, 0x04, 0x84, 0x00, 0xF5, 0xC0}, Form: ExtFormAmdApxRmDest, Feature: ExtFeatureAPX,
		Ref: "Intel APX, LZCNT (EVEX.map4.ND0.NF.W1 F5 /r); measured 2026-10-31 on GNU as 2.46.1"},

	// The plain new-data-destination words: EVEX.ND laid, EVEX.NF clear,
	// the destination in EVEX.vvvv, no .NF spelling on any operand.  The
	// census kernel's seven statements open each shape and every word
	// beside them is measured on GNU as 2.46.1 under --64 (2026-10-31),
	// the oracle the toolchain's refusal leaves.  The table order is the
	// oracle's reading: under one mnemonic the reg-field-first form is
	// listed ahead of the r/m-first one, because a register-register
	// statement has two lawful words and the one binutils lays is the
	// reg-first one (measured: add %eax, %ebx, %ecx lays 62 f4 74 18 01
	// c3, sub %ecx, %edx, %eax lays 62 f4 7c 18 29 ca); the memory-first
	// statements reach the r/m-first row only when the reg-first row
	// declines the operand shape.  The multiply and the conditional move
	// carry the r/m-first row alone: the oracle reads their first source
	// in the r/m field (measured: imul (%rbx), %eax, %ecx lays 62 f4 74
	// 18 af 03, cmove %rax, %rbx, %rcx lays 62 f4 f4 18 44 d8) and spells
	// no register-first word for them at all.  The add's immediate words
	// ride /0, the sub's /5, the NEG word /3 and the rotate /1, named by
	// the row's ApxSlash.  The rotate count names no field: the word
	// takes CL, and the oracle refuses every other naming (measured: ror
	// %dl, %edx, %ebx and ror %ecx, %edx, %ebx answer "operand type
	// mismatch for `ror'").  The extended registers ride the form: the
	// high destination reaches EVEX.V bar prime and the high sources the
	// prime bits the head lays (measured: add %ecx, (%rbx), %r16d lays
	// 62 f4 7c 10 01 0b, inc %r17, %r18 lays 62 fc ec 10 ff c1).
	{Name: "ADDL", Summary: "Add two doubleword sources into a doubleword register destination, the plain new-data-destination word",
		Bytes: []byte{0x62, 0x04, 0x04, 0x00, 0x01, 0xC0}, Form: ExtFormAmdApxNddSrcRm, Feature: ExtFeatureAPX,
		Ref: "Intel APX, ADD (EVEX.map4.ND1.NF0.W0 01 /r); measured 2026-10-31 on GNU as 2.46.1"},
	{Name: "ADDL", Summary: "Add a doubleword r/m source and a doubleword register into a doubleword register destination, the plain new-data-destination word",
		Bytes: []byte{0x62, 0x04, 0x04, 0x00, 0x03, 0xC0}, Form: ExtFormAmdApxNddRmSrc, Feature: ExtFeatureAPX,
		Ref: "Intel APX, ADD (EVEX.map4.ND1.NF0.W0 03 /r); measured 2026-10-31 on GNU as 2.46.1"},
	{Name: "ADDL", Summary: "Add an imm8 doubleword into an r/m operand and write a doubleword register destination, the plain new-data-destination word",
		Bytes: []byte{0x62, 0x04, 0x04, 0x00, 0x83, 0xC0}, Form: ExtFormAmdApxNddImmRm, Feature: ExtFeatureAPX,
		Ref: "Intel APX, ADD (EVEX.map4.ND1.NF0.W0 83 /0 ib); measured 2026-10-31 on GNU as 2.46.1"},
	{Name: "ADDL", Summary: "Add an imm32 doubleword into an r/m operand and write a doubleword register destination, the plain new-data-destination word",
		Bytes: []byte{0x62, 0x04, 0x04, 0x00, 0x81, 0xC0}, Form: ExtFormAmdApxNddImmRm, Feature: ExtFeatureAPX,
		Ref: "Intel APX, ADD (EVEX.map4.ND1.NF0.W0 81 /0 id); measured 2026-10-31 on GNU as 2.46.1"},
	{Name: "ADDQ", Summary: "Add two quadword sources into a quadword register destination, the plain new-data-destination word",
		Bytes: []byte{0x62, 0x04, 0x84, 0x00, 0x01, 0xC0}, Form: ExtFormAmdApxNddSrcRm, Feature: ExtFeatureAPX,
		Ref: "Intel APX, ADD (EVEX.map4.ND1.NF0.W1 01 /r); measured 2026-10-31 on GNU as 2.46.1"},
	{Name: "ADDQ", Summary: "Add a quadword r/m source and a quadword register into a quadword register destination, the plain new-data-destination word",
		Bytes: []byte{0x62, 0x04, 0x84, 0x00, 0x03, 0xC0}, Form: ExtFormAmdApxNddRmSrc, Feature: ExtFeatureAPX,
		Ref: "Intel APX, ADD (EVEX.map4.ND1.NF0.W1 03 /r); measured 2026-10-31 on GNU as 2.46.1"},
	{Name: "ADDQ", Summary: "Add an imm8 quadword into an r/m operand and write a quadword register destination, the plain new-data-destination word",
		Bytes: []byte{0x62, 0x04, 0x84, 0x00, 0x83, 0xC0}, Form: ExtFormAmdApxNddImmRm, Feature: ExtFeatureAPX,
		Ref: "Intel APX, ADD (EVEX.map4.ND1.NF0.W1 83 /0 ib); measured 2026-10-31 on GNU as 2.46.1"},
	{Name: "ADDQ", Summary: "Add an imm32 quadword into an r/m operand and write a quadword register destination, the plain new-data-destination word",
		Bytes: []byte{0x62, 0x04, 0x84, 0x00, 0x81, 0xC0}, Form: ExtFormAmdApxNddImmRm, Feature: ExtFeatureAPX,
		Ref: "Intel APX, ADD (EVEX.map4.ND1.NF0.W1 81 /0 id); measured 2026-10-31 on GNU as 2.46.1"},
	{Name: "SUBL", Summary: "Subtract a doubleword source from a doubleword r/m into a doubleword register destination, the plain new-data-destination word",
		Bytes: []byte{0x62, 0x04, 0x04, 0x00, 0x29, 0xC0}, Form: ExtFormAmdApxNddSrcRm, Feature: ExtFeatureAPX,
		Ref: "Intel APX, SUB (EVEX.map4.ND1.NF0.W0 29 /r); measured 2026-10-31 on GNU as 2.46.1"},
	{Name: "SUBL", Summary: "Subtract a doubleword register from a doubleword r/m source into a doubleword register destination, the plain new-data-destination word",
		Bytes: []byte{0x62, 0x04, 0x04, 0x00, 0x2B, 0xC0}, Form: ExtFormAmdApxNddRmSrc, Feature: ExtFeatureAPX,
		Ref: "Intel APX, SUB (EVEX.map4.ND1.NF0.W0 2B /r); measured 2026-10-31 on GNU as 2.46.1"},
	{Name: "SUBL", Summary: "Subtract an imm8 doubleword from an r/m operand into a doubleword register destination, the plain new-data-destination word",
		Bytes: []byte{0x62, 0x04, 0x04, 0x00, 0x83, 0xC0}, ApxSlash: 5, Form: ExtFormAmdApxNddImmRm, Feature: ExtFeatureAPX,
		Ref: "Intel APX, SUB (EVEX.map4.ND1.NF0.W0 83 /5 ib); measured 2026-10-31 on GNU as 2.46.1"},
	{Name: "SUBL", Summary: "Subtract an imm32 doubleword from an r/m operand into a doubleword register destination, the plain new-data-destination word",
		Bytes: []byte{0x62, 0x04, 0x04, 0x00, 0x81, 0xC0}, ApxSlash: 5, Form: ExtFormAmdApxNddImmRm, Feature: ExtFeatureAPX,
		Ref: "Intel APX, SUB (EVEX.map4.ND1.NF0.W0 81 /5 id); measured 2026-10-31 on GNU as 2.46.1"},
	{Name: "SUBQ", Summary: "Subtract a quadword source from a quadword r/m into a quadword register destination, the plain new-data-destination word",
		Bytes: []byte{0x62, 0x04, 0x84, 0x00, 0x29, 0xC0}, Form: ExtFormAmdApxNddSrcRm, Feature: ExtFeatureAPX,
		Ref: "Intel APX, SUB (EVEX.map4.ND1.NF0.W1 29 /r); measured 2026-10-31 on GNU as 2.46.1"},
	{Name: "SUBQ", Summary: "Subtract a quadword register from a quadword r/m source into a quadword register destination, the plain new-data-destination word",
		Bytes: []byte{0x62, 0x04, 0x84, 0x00, 0x2B, 0xC0}, Form: ExtFormAmdApxNddRmSrc, Feature: ExtFeatureAPX,
		Ref: "Intel APX, SUB (EVEX.map4.ND1.NF0.W1 2B /r); measured 2026-10-31 on GNU as 2.46.1"},
	{Name: "SUBQ", Summary: "Subtract an imm8 quadword from an r/m operand into a quadword register destination, the plain new-data-destination word",
		Bytes: []byte{0x62, 0x04, 0x84, 0x00, 0x83, 0xC0}, ApxSlash: 5, Form: ExtFormAmdApxNddImmRm, Feature: ExtFeatureAPX,
		Ref: "Intel APX, SUB (EVEX.map4.ND1.NF0.W1 83 /5 ib); measured 2026-10-31 on GNU as 2.46.1"},
	{Name: "SUBQ", Summary: "Subtract an imm32 quadword from an r/m operand into a quadword register destination, the plain new-data-destination word",
		Bytes: []byte{0x62, 0x04, 0x84, 0x00, 0x81, 0xC0}, ApxSlash: 5, Form: ExtFormAmdApxNddImmRm, Feature: ExtFeatureAPX,
		Ref: "Intel APX, SUB (EVEX.map4.ND1.NF0.W1 81 /5 id); measured 2026-10-31 on GNU as 2.46.1"},
	{Name: "INCL", Summary: "Increment a doubleword r/m operand into a doubleword register destination, the plain new-data-destination word",
		Bytes: []byte{0x62, 0x04, 0x04, 0x00, 0xFF, 0xC0}, Form: ExtFormAmdApxNddRm, Feature: ExtFeatureAPX,
		Ref: "Intel APX, INC (EVEX.map4.ND1.NF0.W0 FF /0); measured 2026-10-31 on GNU as 2.46.1"},
	{Name: "INCQ", Summary: "Increment a quadword r/m operand into a quadword register destination, the plain new-data-destination word",
		Bytes: []byte{0x62, 0x04, 0x84, 0x00, 0xFF, 0xC0}, Form: ExtFormAmdApxNddRm, Feature: ExtFeatureAPX,
		Ref: "Intel APX, INC (EVEX.map4.ND1.NF0.W1 FF /0); measured 2026-10-31 on GNU as 2.46.1"},
	{Name: "NEGL", Summary: "Negate a doubleword r/m operand into a doubleword register destination, the plain new-data-destination word",
		Bytes: []byte{0x62, 0x04, 0x04, 0x00, 0xF7, 0xC0}, ApxSlash: 3, Form: ExtFormAmdApxNddRm, Feature: ExtFeatureAPX,
		Ref: "Intel APX, NEG (EVEX.map4.ND1.NF0.W0 F7 /3); measured 2026-10-31 on GNU as 2.46.1"},
	{Name: "NEGQ", Summary: "Negate a quadword r/m operand into a quadword register destination, the plain new-data-destination word",
		Bytes: []byte{0x62, 0x04, 0x84, 0x00, 0xF7, 0xC0}, ApxSlash: 3, Form: ExtFormAmdApxNddRm, Feature: ExtFeatureAPX,
		Ref: "Intel APX, NEG (EVEX.map4.ND1.NF0.W1 F7 /3); measured 2026-10-31 on GNU as 2.46.1"},
	{Name: "IMULL", Summary: "Multiply a doubleword r/m source by a doubleword register into a doubleword register destination, the plain new-data-destination word",
		Bytes: []byte{0x62, 0x04, 0x04, 0x00, 0xAF, 0xC0}, Form: ExtFormAmdApxNddRmSrc, Feature: ExtFeatureAPX,
		Ref: "Intel APX, IMUL (EVEX.map4.ND1.NF0.W0 AF /r); measured 2026-10-31 on GNU as 2.46.1"},
	{Name: "IMULQ", Summary: "Multiply a quadword r/m source by a quadword register into a quadword register destination, the plain new-data-destination word",
		Bytes: []byte{0x62, 0x04, 0x84, 0x00, 0xAF, 0xC0}, Form: ExtFormAmdApxNddRmSrc, Feature: ExtFeatureAPX,
		Ref: "Intel APX, IMUL (EVEX.map4.ND1.NF0.W1 AF /r); measured 2026-10-31 on GNU as 2.46.1"},
	{Name: "RORL", Summary: "Rotate a doubleword r/m operand right by CL into a doubleword register destination, the plain new-data-destination word",
		Bytes: []byte{0x62, 0x04, 0x04, 0x00, 0xD3, 0xC0}, ApxSlash: 1, Form: ExtFormAmdApxNddCount, Feature: ExtFeatureAPX,
		Ref: "Intel APX, ROR (EVEX.map4.ND1.NF0.W0 D3 /1); measured 2026-10-31 on GNU as 2.46.1"},
	{Name: "RORQ", Summary: "Rotate a quadword r/m operand right by CL into a quadword register destination, the plain new-data-destination word",
		Bytes: []byte{0x62, 0x04, 0x84, 0x00, 0xD3, 0xC0}, ApxSlash: 1, Form: ExtFormAmdApxNddCount, Feature: ExtFeatureAPX,
		Ref: "Intel APX, ROR (EVEX.map4.ND1.NF0.W1 D3 /1); measured 2026-10-31 on GNU as 2.46.1"},
	{Name: "CMOVLEQ", Summary: "Conditionally move a doubleword, the plain new-data-destination word",
		Bytes: []byte{0x62, 0x04, 0x04, 0x00, 0x44, 0xC0}, Form: ExtFormAmdApxNddRmSrc, Feature: ExtFeatureAPX,
		Ref: "Intel APX, CMOVcc (EVEX.map4.ND1.NF0.W0 44 /r); measured 2026-10-31 on GNU as 2.46.1"},
	{Name: "CMOVQEQ", Summary: "Conditionally move a quadword, the plain new-data-destination word",
		Bytes: []byte{0x62, 0x04, 0x84, 0x00, 0x44, 0xC0}, Form: ExtFormAmdApxNddRmSrc, Feature: ExtFeatureAPX,
		Ref: "Intel APX, CMOVcc (EVEX.map4.ND1.NF0.W1 44 /r); measured 2026-10-31 on GNU as 2.46.1"},

	// The KeyLocker wide AES set: the four enc/dec words over the two
	// key sizes, F3-prefixed 0F38 slashes whose ModR/M reg field names
	// the instruction itself: /0 encrypts at 128-bit keys, /1 decrypts
	// at 128, /2 encrypts at 256, /3 decrypts at 256, and whose single
	// memory operand is the whole spelling.  The words carry no register
	// operand of their own: the chain state and the key schedule the
	// manual gives them ride the implicit registers the family names,
	// which no operand of the statement can reach.  The local GNU
	// assembler is the oracle and lays every row's word (measured
	// 2026-10-29 on as 2.46.1 under -march=corei7+widekl, each read back
	// by objdump); go tool asm knows none of the four ("unrecognized
	// instruction", the sweep-3 census agrees).  A register in the
	// operand position refuses as it does on the family's hint-slash
	// kin: "operand type mismatch for `aesencwide128kl'", measured the
	// same day.  The displacement choices stay the classic ones no
	// legacy word scales, RSP and R12 demanding the SIB byte, RBP and
	// R13 the forced displacement, and REX.B and REX.X extending base
	// and index into 8-15.
	{Name: "AESENCWIDE128KL", Summary: "Perform one AES encryption round for 128-bit keys over the four wide KeyLocker lanes",
		Bytes: []byte{0xF3, 0x0F, 0x38, 0xD8, 0x00}, Form: ExtFormAmdMem8, Feature: ExtFeatureWideKL,
		Ref: "Intel AES Key Locker, AESENCWIDE128KL (F3 0F 38 D8 /0)"},
	{Name: "AESDECWIDE128KL", Summary: "Perform one AES decryption round for 128-bit keys over the four wide KeyLocker lanes",
		Bytes: []byte{0xF3, 0x0F, 0x38, 0xD8, 0x08}, Form: ExtFormAmdMem8, Feature: ExtFeatureWideKL,
		Ref: "Intel AES Key Locker, AESDECWIDE128KL (F3 0F 38 D8 /1)"},
	{Name: "AESENCWIDE256KL", Summary: "Perform one AES encryption round for 256-bit keys over the four wide KeyLocker lanes",
		Bytes: []byte{0xF3, 0x0F, 0x38, 0xD8, 0x10}, Form: ExtFormAmdMem8, Feature: ExtFeatureWideKL,
		Ref: "Intel AES Key Locker, AESENCWIDE256KL (F3 0F 38 D8 /2)"},
	{Name: "AESDECWIDE256KL", Summary: "Perform one AES decryption round for 256-bit keys over the four wide KeyLocker lanes",
		Bytes: []byte{0xF3, 0x0F, 0x38, 0xD8, 0x18}, Form: ExtFormAmdMem8, Feature: ExtFeatureWideKL,
		Ref: "Intel AES Key Locker, AESDECWIDE256KL (F3 0F 38 D8 /3)"},

	// The MOVRS read-shared vector loads, the AVX10.2 set the ISE
	// reference's MOVRS chapter names: VMOVRSB, VMOVRSW, VMOVRSD and
	// VMOVRSQ move the read-shared bytes, words, doublewords or quadwords
	// of a full-width memory source into the vector destination under the
	// write mask, the hint the manual gives the caches for data about to
	// be read-shared between processors.  EVEX map 5 carries them, F2
	// naming the byte and word pair and F3 the doubleword and quadword
	// one, EVEX.W splitting each pair by element.  The memory operand
	// reads the destination's whole width with no embedded broadcast, the
	// tuple the manual spells FULLMEM, and the compressed displacement
	// scales by the vector width, the quotient GNU as 2.46.1 lays for the
	// words quoted here (the load with no register form of its own: the
	// register destination rides the ModR/M reg field alone; go tool asm
	// knows no mnemonic of the family, the sweep-3 census agrees).
	{Name: "VMOVRSB", Summary: "Move read-shared bytes from full-width memory to a vector under the write mask",
		Bytes: []byte{0x62, 0x05, 0x07, 0x00, 0x6F, 0xC0}, Form: ExtFormAmdMemVec, Mask: true, Feature: ExtFeatureMovrs,
		Ref: "Intel ISE 319433-062, VMOVRSB (EVEX.128.F2.MAP5.W0 6F /r)"},
	{Name: "VMOVRSB", Summary: "Move read-shared bytes from full-width memory to a vector under the write mask",
		Bytes: []byte{0x62, 0x05, 0x07, 0x20, 0x6F, 0xC0}, Form: ExtFormAmdMemVec, Mask: true, Feature: ExtFeatureMovrs,
		Ref: "Intel ISE 319433-062, VMOVRSB (EVEX.256.F2.MAP5.W0 6F /r)"},
	{Name: "VMOVRSB", Summary: "Move read-shared bytes from full-width memory to a vector under the write mask",
		Bytes: []byte{0x62, 0x05, 0x07, 0x40, 0x6F, 0xC0}, Form: ExtFormAmdMemVec, Mask: true, Feature: ExtFeatureMovrs,
		Ref: "Intel ISE 319433-062, VMOVRSB (EVEX.512.F2.MAP5.W0 6F /r)"},
	{Name: "VMOVRSW", Summary: "Move read-shared words from full-width memory to a vector under the write mask",
		Bytes: []byte{0x62, 0x05, 0x87, 0x00, 0x6F, 0xC0}, Form: ExtFormAmdMemVec, Mask: true, Feature: ExtFeatureMovrs,
		Ref: "Intel ISE 319433-062, VMOVRSW (EVEX.128.F2.MAP5.W1 6F /r)"},
	{Name: "VMOVRSW", Summary: "Move read-shared words from full-width memory to a vector under the write mask",
		Bytes: []byte{0x62, 0x05, 0x87, 0x20, 0x6F, 0xC0}, Form: ExtFormAmdMemVec, Mask: true, Feature: ExtFeatureMovrs,
		Ref: "Intel ISE 319433-062, VMOVRSW (EVEX.256.F2.MAP5.W1 6F /r)"},
	{Name: "VMOVRSW", Summary: "Move read-shared words from full-width memory to a vector under the write mask",
		Bytes: []byte{0x62, 0x05, 0x87, 0x40, 0x6F, 0xC0}, Form: ExtFormAmdMemVec, Mask: true, Feature: ExtFeatureMovrs,
		Ref: "Intel ISE 319433-062, VMOVRSW (EVEX.512.F2.MAP5.W1 6F /r)"},
	{Name: "VMOVRSD", Summary: "Move read-shared doublewords from full-width memory to a vector under the write mask",
		Bytes: []byte{0x62, 0x05, 0x06, 0x00, 0x6F, 0xC0}, Form: ExtFormAmdMemVec, Mask: true, Feature: ExtFeatureMovrs,
		Ref: "Intel ISE 319433-062, VMOVRSD (EVEX.128.F3.MAP5.W0 6F /r)"},
	{Name: "VMOVRSD", Summary: "Move read-shared doublewords from full-width memory to a vector under the write mask",
		Bytes: []byte{0x62, 0x05, 0x06, 0x20, 0x6F, 0xC0}, Form: ExtFormAmdMemVec, Mask: true, Feature: ExtFeatureMovrs,
		Ref: "Intel ISE 319433-062, VMOVRSD (EVEX.256.F3.MAP5.W0 6F /r)"},
	{Name: "VMOVRSD", Summary: "Move read-shared doublewords from full-width memory to a vector under the write mask",
		Bytes: []byte{0x62, 0x05, 0x06, 0x40, 0x6F, 0xC0}, Form: ExtFormAmdMemVec, Mask: true, Feature: ExtFeatureMovrs,
		Ref: "Intel ISE 319433-062, VMOVRSD (EVEX.512.F3.MAP5.W0 6F /r)"},
	{Name: "VMOVRSQ", Summary: "Move read-shared quadwords from full-width memory to a vector under the write mask",
		Bytes: []byte{0x62, 0x05, 0x86, 0x00, 0x6F, 0xC0}, Form: ExtFormAmdMemVec, Mask: true, Feature: ExtFeatureMovrs,
		Ref: "Intel ISE 319433-062, VMOVRSQ (EVEX.128.F3.MAP5.W1 6F /r)"},
	{Name: "VMOVRSQ", Summary: "Move read-shared quadwords from full-width memory to a vector under the write mask",
		Bytes: []byte{0x62, 0x05, 0x86, 0x20, 0x6F, 0xC0}, Form: ExtFormAmdMemVec, Mask: true, Feature: ExtFeatureMovrs,
		Ref: "Intel ISE 319433-062, VMOVRSQ (EVEX.256.F3.MAP5.W1 6F /r)"},
	{Name: "VMOVRSQ", Summary: "Move read-shared quadwords from full-width memory to a vector under the write mask",
		Bytes: []byte{0x62, 0x05, 0x86, 0x40, 0x6F, 0xC0}, Form: ExtFormAmdMemVec, Mask: true, Feature: ExtFeatureMovrs,
		Ref: "Intel ISE 319433-062, VMOVRSQ (EVEX.512.F3.MAP5.W1 6F /r)"},

	// The AMD AVX512-BMM set: the bit-matrix multiply-accumulate pair and
	// the bit-reverse byte, the words of EVEX map 6.  The pair,
	// VBMACOR16X16X16 and VBMACXOR16X16X16, accumulates the 16×16 bit-matrix
	// product of its sources into the destination with the accumulate-or and
	// accumulate-xor reduction; it takes no write mask, the destination
	// riding the ModR/M reg field, the first source VEX.vvvv and the second
	// the r/m field with the full-width memory shape beside it (the GNU
	// assembler refuses {%k1} outright: "unsupported masking for
	// `vbmacor16x16x16'", measured).  VBITREVB reverses the bits of every
	// byte, the write mask and zeroing the manual spells allowed on the
	// vector destination, the source full width with no broadcast
	// ("unsupported broadcast for `vbitrevb'", measured).  The triple splits
	// by EVEX.W: W0 the or-accumulate and the reverse, W1 the
	// xor-accumulate; the multiply pair encodes at the 256- and 512-bit
	// lengths only, the reverse at all three, every width the rows encode
	// the class its own L'L names.  The local GNU assembler 2.46.1 under
	// -march=corei7+avx512f+avx512bw+avx512vl+avx512_bmm is the oracle and
	// lays every golden word the tests quote; go tool asm knows none of the
	// three ("unrecognized instruction", the sweep-3 census agrees).
	{Name: "VBMACOR16X16X16", Summary: "Accumulate the OR-reduced 16 by 16 bit-matrix product into a vector, the 256-bit form",
		Bytes: []byte{0x62, 0x06, 0x04, 0x20, 0x80, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Feature: ExtFeatureAVX512BMM,
		Ref: "AMD AVX512-BMM, VBMACOR16X16X16 (EVEX.256.NP.MAP6.W0 80 /r)"},
	{Name: "VBMACOR16X16X16", Summary: "Accumulate the OR-reduced 16 by 16 bit-matrix product into a vector, the 512-bit form",
		Bytes: []byte{0x62, 0x06, 0x04, 0x40, 0x80, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Feature: ExtFeatureAVX512BMM,
		Ref: "AMD AVX512-BMM, VBMACOR16X16X16 (EVEX.512.NP.MAP6.W0 80 /r)"},
	{Name: "VBMACXOR16X16X16", Summary: "Accumulate the XOR-reduced 16 by 16 bit-matrix product into a vector, the 256-bit form",
		Bytes: []byte{0x62, 0x06, 0x84, 0x20, 0x80, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Feature: ExtFeatureAVX512BMM,
		Ref: "AMD AVX512-BMM, VBMACXOR16X16X16 (EVEX.256.NP.MAP6.W1 80 /r)"},
	{Name: "VBMACXOR16X16X16", Summary: "Accumulate the XOR-reduced 16 by 16 bit-matrix product into a vector, the 512-bit form",
		Bytes: []byte{0x62, 0x06, 0x84, 0x40, 0x80, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Feature: ExtFeatureAVX512BMM,
		Ref: "AMD AVX512-BMM, VBMACXOR16X16X16 (EVEX.512.NP.MAP6.W1 80 /r)"},
	{Name: "VBITREVB", Summary: "Reverse the bits of every byte of a vector into its destination",
		Bytes: []byte{0x62, 0x06, 0x04, 0x00, 0x81, 0xC0}, Form: ExtFormAmdVec2, Mem: 1, Mask: true, Feature: ExtFeatureAVX512BMM,
		Ref: "AMD AVX512-BMM, VBITREVB (EVEX.128.NP.MAP6.W0 81 /r)"},
	{Name: "VBITREVB", Summary: "Reverse the bits of every byte of a vector into its destination",
		Bytes: []byte{0x62, 0x06, 0x04, 0x20, 0x81, 0xC0}, Form: ExtFormAmdVec2, Mem: 1, Mask: true, Feature: ExtFeatureAVX512BMM,
		Ref: "AMD AVX512-BMM, VBITREVB (EVEX.256.NP.MAP6.W0 81 /r)"},
	{Name: "VBITREVB", Summary: "Reverse the bits of every byte of a vector into its destination",
		Bytes: []byte{0x62, 0x06, 0x04, 0x40, 0x81, 0xC0}, Form: ExtFormAmdVec2, Mem: 1, Mask: true, Feature: ExtFeatureAVX512BMM,
		Ref: "AMD AVX512-BMM, VBITREVB (EVEX.512.NP.MAP6.W0 81 /r)"},
	// The AVX-NE-CONVERT family: the non-enabling conversions between the
	// BF16, FP16 and single-precision lanes over the two-byte VEX escape
	// alone, the words a machine with the AVX-NE-CONVERT CPUID bit and no
	// AVX-512 executes.  The broadcast pair loads one 16-bit element from
	// memory and splats its FP32 conversion across the lanes, B1 in
	// 0F38.W0 with F3 naming the BF16 source and 66 the FP16 one; the
	// element-select quad converts the even or the odd elements of a packed
	// 16-bit source into FP32, B0 with the mandatory prefix naming the
	// source format and the half of it, E and O, that survives, F3 the odd
	// BF16 elements, 66 the even ones, F2 the odd FP16 ones and no prefix
	// at all the even FP16 ones; and the narrow convert truncates packed
	// single precision into BF16 over the F3-prefixed opcode 72 the AVX512
	// family shares, the X and Y spellings naming the 128- and 256-bit VEX
	// widths whose destination stays the XMM class.  The broadcast pair and
	// the element-select quad read their source from memory alone, m16 for
	// the broadcasts and the destination's width for the quad, the register
	// spellings the local GNU assembler refuses ("operand type mismatch",
	// measured on as 2.46.1 under -march=corei7+avx_ne_convert), and no
	// row takes a write mask, a broadcast or a rounding control, the VEX
	// escape carrying none of them.  Every golden vector below quotes the
	// local GNU assembler byte for byte.
	{Name: "VBCSTNEBF162PS", Summary: "Load one BF16 element and broadcast its FP32 conversion",
		Bytes: []byte{0xC4, 0x02, 0x02, 0xB1, 0xC0}, Form: ExtFormAmdMemVec, Vex: true, Feature: ExtFeatureAVXNEConvert,
		Ref: "Intel SDM Vol. 2C, VBCSTNEBF162PS (VEX.128.F3.0F38.W0 B1 /r)"},
	{Name: "VBCSTNEBF162PS", Summary: "Load one BF16 element and broadcast its FP32 conversion",
		Bytes: []byte{0xC4, 0x02, 0x06, 0xB1, 0xC0}, Form: ExtFormAmdMemVec, Vex: true, Feature: ExtFeatureAVXNEConvert,
		Ref: "Intel SDM Vol. 2C, VBCSTNEBF162PS (VEX.256.F3.0F38.W0 B1 /r)"},
	{Name: "VBCSTNESH2PS", Summary: "Load one FP16 element and broadcast its FP32 conversion",
		Bytes: []byte{0xC4, 0x02, 0x01, 0xB1, 0xC0}, Form: ExtFormAmdMemVec, Vex: true, Feature: ExtFeatureAVXNEConvert,
		Ref: "Intel SDM Vol. 2C, VBCSTNESH2PS (VEX.128.66.0F38.W0 B1 /r)"},
	{Name: "VBCSTNESH2PS", Summary: "Load one FP16 element and broadcast its FP32 conversion",
		Bytes: []byte{0xC4, 0x02, 0x05, 0xB1, 0xC0}, Form: ExtFormAmdMemVec, Vex: true, Feature: ExtFeatureAVXNEConvert,
		Ref: "Intel SDM Vol. 2C, VBCSTNESH2PS (VEX.256.66.0F38.W0 B1 /r)"},
	{Name: "VCVTNEOBF162PS", Summary: "Convert the odd elements of packed BF16 values to packed single precision",
		Bytes: []byte{0xC4, 0x02, 0x03, 0xB0, 0xC0}, Form: ExtFormAmdMemVec, Vex: true, Feature: ExtFeatureAVXNEConvert,
		Ref: "Intel SDM Vol. 2C, VCVTNEOBF162PS (VEX.128.F2.0F38.W0 B0 /r)"},
	{Name: "VCVTNEOBF162PS", Summary: "Convert the odd elements of packed BF16 values to packed single precision",
		Bytes: []byte{0xC4, 0x02, 0x07, 0xB0, 0xC0}, Form: ExtFormAmdMemVec, Vex: true, Feature: ExtFeatureAVXNEConvert,
		Ref: "Intel SDM Vol. 2C, VCVTNEOBF162PS (VEX.256.F2.0F38.W0 B0 /r)"},
	{Name: "VCVTNEOPH2PS", Summary: "Convert the odd elements of packed FP16 values to packed single precision",
		Bytes: []byte{0xC4, 0x02, 0x00, 0xB0, 0xC0}, Form: ExtFormAmdMemVec, Vex: true, Feature: ExtFeatureAVXNEConvert,
		Ref: "Intel SDM Vol. 2C, VCVTNEOPH2PS (VEX.128.NP.0F38.W0 B0 /r)"},
	{Name: "VCVTNEOPH2PS", Summary: "Convert the odd elements of packed FP16 values to packed single precision",
		Bytes: []byte{0xC4, 0x02, 0x04, 0xB0, 0xC0}, Form: ExtFormAmdMemVec, Vex: true, Feature: ExtFeatureAVXNEConvert,
		Ref: "Intel SDM Vol. 2C, VCVTNEOPH2PS (VEX.256.NP.0F38.W0 B0 /r)"},
	{Name: "VCVTNEEBF162PS", Summary: "Convert the even elements of packed BF16 values to packed single precision",
		Bytes: []byte{0xC4, 0x02, 0x02, 0xB0, 0xC0}, Form: ExtFormAmdMemVec, Vex: true, Feature: ExtFeatureAVXNEConvert,
		Ref: "Intel SDM Vol. 2C, VCVTNEEBF162PS (VEX.128.F3.0F38.W0 B0 /r)"},
	{Name: "VCVTNEEBF162PS", Summary: "Convert the even elements of packed BF16 values to packed single precision",
		Bytes: []byte{0xC4, 0x02, 0x06, 0xB0, 0xC0}, Form: ExtFormAmdMemVec, Vex: true, Feature: ExtFeatureAVXNEConvert,
		Ref: "Intel SDM Vol. 2C, VCVTNEEBF162PS (VEX.256.F3.0F38.W0 B0 /r)"},
	{Name: "VCVTNEEPH2PS", Summary: "Convert the even elements of packed FP16 values to packed single precision",
		Bytes: []byte{0xC4, 0x02, 0x01, 0xB0, 0xC0}, Form: ExtFormAmdMemVec, Vex: true, Feature: ExtFeatureAVXNEConvert,
		Ref: "Intel SDM Vol. 2C, VCVTNEEPH2PS (VEX.128.66.0F38.W0 B0 /r)"},
	{Name: "VCVTNEEPH2PS", Summary: "Convert the even elements of packed FP16 values to packed single precision",
		Bytes: []byte{0xC4, 0x02, 0x05, 0xB0, 0xC0}, Form: ExtFormAmdMemVec, Vex: true, Feature: ExtFeatureAVXNEConvert,
		Ref: "Intel SDM Vol. 2C, VCVTNEEPH2PS (VEX.256.66.0F38.W0 B0 /r)"},
	{Name: "VCVTNEPS2BF16X", Summary: "Convert packed single precision to packed BF16, truncating, 128-bit source",
		Bytes: []byte{0xC4, 0x02, 0x02, 0x72, 0xC0}, Form: ExtFormAmdVec2, Mem: 1, Vex: true, Feature: ExtFeatureAVXNEConvert,
		Ref: "Intel SDM Vol. 2C, VCVTNEPS2BF16X (VEX.128.F3.0F38.W0 72 /r)"},
	{Name: "VCVTNEPS2BF16Y", Summary: "Convert packed single precision to packed BF16, truncating, half-width destination",
		Bytes: []byte{0xC4, 0x02, 0x06, 0x72, 0xC0}, Form: ExtFormAmdVec2Half, Mem: 1, Vex: true, Feature: ExtFeatureAVXNEConvert,
		Ref: "Intel SDM Vol. 2C, VCVTNEPS2BF16Y (VEX.256.F3.0F38.W0 72 /r, XMM destination)"},
	// The EVEX twins of the suffixed names, the AVX512-BF16 family's masked
	// memory words: the plain VCVTNEPS2BF16 rows carry the 512-bit word
	// alone in this registry, and the masked m128 and m256 statements
	// resolve these rows through the suffix the VEX spellings made (the
	// GNU assembler taking vcvtneps2bf16x 0x10(%rcx),%xmm2{%k5} = 62 f2 7e
	// 0d 72 51 01 and the Y word beside it, measured 2026-10-21).  The m32
	// broadcast rides both rows beside the plain source, the shape the
	// plain name spells at the same widths.  The VEX rows stay ahead in the
	// table, so an unmasked low-register statement keeps the VEX bytes and
	// a write mask, a register above 15 or a broadcast resolves the EVEX
	// row of the same name, the split the VNNI families established.
	{Name: "VCVTNEPS2BF16X", Summary: "Convert packed single precision to packed BF16, truncating, the 128-bit memory source under a write mask",
		Bytes: []byte{0x62, 0x02, 0x06, 0x00, 0x72, 0xC0}, Form: ExtFormAmdVec2Half, Mem: 1, Mask: true, Bcast: true, Elem: 4, Feature: ExtFeatureBF16,
		Ref: "Intel SDM Vol. 2C, VCVTNEPS2BF16 (EVEX.128.F3.0F38.W0 72 /r, m128/m32bcst source, the length-suffixed spelling)"},
	{Name: "VCVTNEPS2BF16Y", Summary: "Convert packed single precision to packed BF16, truncating, the 256-bit memory source under a write mask",
		Bytes: []byte{0x62, 0x02, 0x06, 0x20, 0x72, 0xC0}, Form: ExtFormAmdVec2Half, Mem: 1, Mask: true, Bcast: true, Elem: 4, Feature: ExtFeatureBF16,
		Ref: "Intel SDM Vol. 2C, VCVTNEPS2BF16 (EVEX.256.F3.0F38.W0 72 /r, m256/m32bcst source, the length-suffixed spelling)"},

	// The AVX10.2 BF16 compares: VCOMISBF16, the ordered scalar compare that
	// sets EFLAGS over one BF16 pair, and VCMPBF16, the packed compare into
	// an opmask under the imm8 predicate the AVX512 compare families carry.
	// VCOMISBF16 is EVEX.128.66.MAP5.W0 2F /r, the single 128-bit row the
	// family spells beside its m16 memory source, and it takes no .SAE: the
	// local GNU assembler refuses the decoration outright ("unsupported
	// static rounding/sae", measured on as 2.46.1), so the entry carries
	// neither Er nor Sae and the layer refuses the spelling the same way.
	// VCMPBF16 is EVEX.NDS.F2.0F3A.W0 C2 /r /ib over the three vector
	// lengths, its opmask destination under the merge mask alone and its
	// memory source carrying the m16 broadcast factor beside the full-width
	// vector; the predicate rides the same imm8[4:0] the FP16 compare
	// masks, which the hardware masks like every compare family.  The span
	// is measured, not assumed: as 2.46.1 answers VCMPBF16 and VCMPPH with
	// the same verdict on every value 0x00..0xff (swept 2026-10-21), the
	// AVX10.2 signalling predicates above 0x1f living in no SDM table, and
	// go tool asm knows neither name.  Every golden vector below quotes the
	// local GNU assembler byte for byte.
	{Name: "VCOMISBF16", Summary: "Compare scalar BF16 values and set EFLAGS",
		Bytes: []byte{0x62, 0x05, 0x05, 0x00, 0x2F, 0xC0}, Form: ExtFormAmdVec2, Mem: 1, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel SDM Vol. 2C, VCOMISBF16 (EVEX.128.66.MAP5.W0 2F /r)"},
	{Name: "VCMPBF16", Summary: "Compare packed BF16 values into an opmask under an imm8 predicate",
		Bytes: []byte{0x62, 0x03, 0x07, 0x00, 0xC2, 0xC0}, Form: ExtFormAmdMask2Imm, Mem: 3, Mask: true, Bcast: true, Elem: 2, Imm8: ExtImm8CmpPredicate, Feature: ExtFeatureAVX102,
		Ref: "Intel SDM Vol. 2C, VCMPBF16 (EVEX.NDS.128.F2.0F3A.W0 C2 /r /ib)"},
	{Name: "VCMPBF16", Summary: "Compare packed BF16 values into an opmask under an imm8 predicate",
		Bytes: []byte{0x62, 0x03, 0x07, 0x20, 0xC2, 0xC0}, Form: ExtFormAmdMask2Imm, Mem: 3, Mask: true, Bcast: true, Elem: 2, Imm8: ExtImm8CmpPredicate, Feature: ExtFeatureAVX102,
		Ref: "Intel SDM Vol. 2C, VCMPBF16 (EVEX.NDS.256.F2.0F3A.W0 C2 /r /ib)"},
	{Name: "VCMPBF16", Summary: "Compare packed BF16 values into an opmask under an imm8 predicate",
		Bytes: []byte{0x62, 0x03, 0x07, 0x40, 0xC2, 0xC0}, Form: ExtFormAmdMask2Imm, Mem: 3, Mask: true, Bcast: true, Elem: 2, Imm8: ExtImm8CmpPredicate, Feature: ExtFeatureAVX102,
		Ref: "Intel SDM Vol. 2C, VCMPBF16 (EVEX.NDS.512.F2.0F3A.W0 C2 /r /ib)"},

	// The AVX10.2 integer-bounded-saturation converts: the twelve
	// directions that turn packed FP16, single-precision and BF16 lanes
	// into integers of the lane's own width, saturating every result into
	// the range the width bounds, signed under the plain mnemonics and
	// unsigned under the U ones, the TT prefix truncating toward zero
	// before the saturation where the plain forms round by MXCSR.  The
	// three source formats split by mandatory prefix on the four opcodes
	// the family shares in MAP5.W0, 69 the plain convert and 6B its
	// unsigned twin, 68 the truncating one and 6A its twin: no prefix at
	// all the FP16 sources, 66 the single-precision ones and F2 the BF16
	// ones, the element a halfword for the 16-bit lanes and a dword for
	// the single-precision ones.  Every destination is write-masked over
	// the three vector lengths and every memory source carries the
	// broadcast factor beside the full-width vector; the rounding control
	// the earliest AVX10.2 drafts carried the local GNU assembler refuses
	// outright ("unknown vector operation", measured on as 2.46.1), the
	// published specification having struck it, so no row takes one.
	// Every golden vector below quotes the local GNU assembler byte for
	// byte.
	{Name: "VCVTPH2IBS", Summary: "Convert packed FP16 values to packed signed 16-bit integers, saturating to the bounded range",
		Bytes: []byte{0x62, 0x05, 0x04, 0x00, 0x69, 0xC0}, Form: ExtFormAmdVec2, Mem: 1, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel AVX10.2 Specification 361050, VCVTPH2IBS (EVEX.128.MAP5.W0 69 /r)"},
	{Name: "VCVTPH2IBS", Summary: "Convert packed FP16 values to packed signed 16-bit integers, saturating to the bounded range",
		Bytes: []byte{0x62, 0x05, 0x04, 0x20, 0x69, 0xC0}, Form: ExtFormAmdVec2, Mem: 1, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel AVX10.2 Specification 361050, VCVTPH2IBS (EVEX.256.MAP5.W0 69 /r)"},
	{Name: "VCVTPH2IBS", Summary: "Convert packed FP16 values to packed signed 16-bit integers, saturating to the bounded range",
		Bytes: []byte{0x62, 0x05, 0x04, 0x40, 0x69, 0xC0}, Form: ExtFormAmdVec2, Mem: 1, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel AVX10.2 Specification 361050, VCVTPH2IBS (EVEX.512.MAP5.W0 69 /r)"},
	{Name: "VCVTPH2IUBS", Summary: "Convert packed FP16 values to packed unsigned 16-bit integers, saturating to the bounded range",
		Bytes: []byte{0x62, 0x05, 0x04, 0x00, 0x6b, 0xC0}, Form: ExtFormAmdVec2, Mem: 1, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel AVX10.2 Specification 361050, VCVTPH2IUBS (EVEX.128.MAP5.W0 6b /r)"},
	{Name: "VCVTPH2IUBS", Summary: "Convert packed FP16 values to packed unsigned 16-bit integers, saturating to the bounded range",
		Bytes: []byte{0x62, 0x05, 0x04, 0x20, 0x6b, 0xC0}, Form: ExtFormAmdVec2, Mem: 1, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel AVX10.2 Specification 361050, VCVTPH2IUBS (EVEX.256.MAP5.W0 6b /r)"},
	{Name: "VCVTPH2IUBS", Summary: "Convert packed FP16 values to packed unsigned 16-bit integers, saturating to the bounded range",
		Bytes: []byte{0x62, 0x05, 0x04, 0x40, 0x6b, 0xC0}, Form: ExtFormAmdVec2, Mem: 1, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel AVX10.2 Specification 361050, VCVTPH2IUBS (EVEX.512.MAP5.W0 6b /r)"},
	{Name: "VCVTTPH2IBS", Summary: "Convert packed FP16 values to packed signed 16-bit integers, truncating, saturating to the bounded range",
		Bytes: []byte{0x62, 0x05, 0x04, 0x00, 0x68, 0xC0}, Form: ExtFormAmdVec2, Mem: 1, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel AVX10.2 Specification 361050, VCVTTPH2IBS (EVEX.128.MAP5.W0 68 /r)"},
	{Name: "VCVTTPH2IBS", Summary: "Convert packed FP16 values to packed signed 16-bit integers, truncating, saturating to the bounded range",
		Bytes: []byte{0x62, 0x05, 0x04, 0x20, 0x68, 0xC0}, Form: ExtFormAmdVec2, Mem: 1, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel AVX10.2 Specification 361050, VCVTTPH2IBS (EVEX.256.MAP5.W0 68 /r)"},
	{Name: "VCVTTPH2IBS", Summary: "Convert packed FP16 values to packed signed 16-bit integers, truncating, saturating to the bounded range",
		Bytes: []byte{0x62, 0x05, 0x04, 0x40, 0x68, 0xC0}, Form: ExtFormAmdVec2, Mem: 1, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel AVX10.2 Specification 361050, VCVTTPH2IBS (EVEX.512.MAP5.W0 68 /r)"},
	{Name: "VCVTTPH2IUBS", Summary: "Convert packed FP16 values to packed unsigned 16-bit integers, truncating, saturating to the bounded range",
		Bytes: []byte{0x62, 0x05, 0x04, 0x00, 0x6a, 0xC0}, Form: ExtFormAmdVec2, Mem: 1, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel AVX10.2 Specification 361050, VCVTTPH2IUBS (EVEX.128.MAP5.W0 6a /r)"},
	{Name: "VCVTTPH2IUBS", Summary: "Convert packed FP16 values to packed unsigned 16-bit integers, truncating, saturating to the bounded range",
		Bytes: []byte{0x62, 0x05, 0x04, 0x20, 0x6a, 0xC0}, Form: ExtFormAmdVec2, Mem: 1, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel AVX10.2 Specification 361050, VCVTTPH2IUBS (EVEX.256.MAP5.W0 6a /r)"},
	{Name: "VCVTTPH2IUBS", Summary: "Convert packed FP16 values to packed unsigned 16-bit integers, truncating, saturating to the bounded range",
		Bytes: []byte{0x62, 0x05, 0x04, 0x40, 0x6a, 0xC0}, Form: ExtFormAmdVec2, Mem: 1, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel AVX10.2 Specification 361050, VCVTTPH2IUBS (EVEX.512.MAP5.W0 6a /r)"},
	{Name: "VCVTPS2IBS", Summary: "Convert packed single-precision values to packed signed 32-bit integers, saturating to the bounded range",
		Bytes: []byte{0x62, 0x05, 0x05, 0x00, 0x69, 0xC0}, Form: ExtFormAmdVec2, Mem: 1, Mask: true, Bcast: true, Elem: 4, Feature: ExtFeatureAVX102,
		Ref: "Intel AVX10.2 Specification 361050, VCVTPS2IBS (EVEX.128.MAP5.W0 69 /r)"},
	{Name: "VCVTPS2IBS", Summary: "Convert packed single-precision values to packed signed 32-bit integers, saturating to the bounded range",
		Bytes: []byte{0x62, 0x05, 0x05, 0x20, 0x69, 0xC0}, Form: ExtFormAmdVec2, Mem: 1, Mask: true, Bcast: true, Elem: 4, Feature: ExtFeatureAVX102,
		Ref: "Intel AVX10.2 Specification 361050, VCVTPS2IBS (EVEX.256.MAP5.W0 69 /r)"},
	{Name: "VCVTPS2IBS", Summary: "Convert packed single-precision values to packed signed 32-bit integers, saturating to the bounded range",
		Bytes: []byte{0x62, 0x05, 0x05, 0x40, 0x69, 0xC0}, Form: ExtFormAmdVec2, Mem: 1, Mask: true, Bcast: true, Elem: 4, Feature: ExtFeatureAVX102,
		Ref: "Intel AVX10.2 Specification 361050, VCVTPS2IBS (EVEX.512.MAP5.W0 69 /r)"},
	{Name: "VCVTPS2IUBS", Summary: "Convert packed single-precision values to packed unsigned 32-bit integers, saturating to the bounded range",
		Bytes: []byte{0x62, 0x05, 0x05, 0x00, 0x6b, 0xC0}, Form: ExtFormAmdVec2, Mem: 1, Mask: true, Bcast: true, Elem: 4, Feature: ExtFeatureAVX102,
		Ref: "Intel AVX10.2 Specification 361050, VCVTPS2IUBS (EVEX.128.MAP5.W0 6b /r)"},
	{Name: "VCVTPS2IUBS", Summary: "Convert packed single-precision values to packed unsigned 32-bit integers, saturating to the bounded range",
		Bytes: []byte{0x62, 0x05, 0x05, 0x20, 0x6b, 0xC0}, Form: ExtFormAmdVec2, Mem: 1, Mask: true, Bcast: true, Elem: 4, Feature: ExtFeatureAVX102,
		Ref: "Intel AVX10.2 Specification 361050, VCVTPS2IUBS (EVEX.256.MAP5.W0 6b /r)"},
	{Name: "VCVTPS2IUBS", Summary: "Convert packed single-precision values to packed unsigned 32-bit integers, saturating to the bounded range",
		Bytes: []byte{0x62, 0x05, 0x05, 0x40, 0x6b, 0xC0}, Form: ExtFormAmdVec2, Mem: 1, Mask: true, Bcast: true, Elem: 4, Feature: ExtFeatureAVX102,
		Ref: "Intel AVX10.2 Specification 361050, VCVTPS2IUBS (EVEX.512.MAP5.W0 6b /r)"},
	{Name: "VCVTTPS2IBS", Summary: "Convert packed single-precision values to packed signed 32-bit integers, truncating, saturating to the bounded range",
		Bytes: []byte{0x62, 0x05, 0x05, 0x00, 0x68, 0xC0}, Form: ExtFormAmdVec2, Mem: 1, Mask: true, Bcast: true, Elem: 4, Feature: ExtFeatureAVX102,
		Ref: "Intel AVX10.2 Specification 361050, VCVTTPS2IBS (EVEX.128.MAP5.W0 68 /r)"},
	{Name: "VCVTTPS2IBS", Summary: "Convert packed single-precision values to packed signed 32-bit integers, truncating, saturating to the bounded range",
		Bytes: []byte{0x62, 0x05, 0x05, 0x20, 0x68, 0xC0}, Form: ExtFormAmdVec2, Mem: 1, Mask: true, Bcast: true, Elem: 4, Feature: ExtFeatureAVX102,
		Ref: "Intel AVX10.2 Specification 361050, VCVTTPS2IBS (EVEX.256.MAP5.W0 68 /r)"},
	{Name: "VCVTTPS2IBS", Summary: "Convert packed single-precision values to packed signed 32-bit integers, truncating, saturating to the bounded range",
		Bytes: []byte{0x62, 0x05, 0x05, 0x40, 0x68, 0xC0}, Form: ExtFormAmdVec2, Mem: 1, Mask: true, Bcast: true, Elem: 4, Feature: ExtFeatureAVX102,
		Ref: "Intel AVX10.2 Specification 361050, VCVTTPS2IBS (EVEX.512.MAP5.W0 68 /r)"},
	{Name: "VCVTTPS2IUBS", Summary: "Convert packed single-precision values to packed unsigned 32-bit integers, truncating, saturating to the bounded range",
		Bytes: []byte{0x62, 0x05, 0x05, 0x00, 0x6a, 0xC0}, Form: ExtFormAmdVec2, Mem: 1, Mask: true, Bcast: true, Elem: 4, Feature: ExtFeatureAVX102,
		Ref: "Intel AVX10.2 Specification 361050, VCVTTPS2IUBS (EVEX.128.MAP5.W0 6a /r)"},
	{Name: "VCVTTPS2IUBS", Summary: "Convert packed single-precision values to packed unsigned 32-bit integers, truncating, saturating to the bounded range",
		Bytes: []byte{0x62, 0x05, 0x05, 0x20, 0x6a, 0xC0}, Form: ExtFormAmdVec2, Mem: 1, Mask: true, Bcast: true, Elem: 4, Feature: ExtFeatureAVX102,
		Ref: "Intel AVX10.2 Specification 361050, VCVTTPS2IUBS (EVEX.256.MAP5.W0 6a /r)"},
	{Name: "VCVTTPS2IUBS", Summary: "Convert packed single-precision values to packed unsigned 32-bit integers, truncating, saturating to the bounded range",
		Bytes: []byte{0x62, 0x05, 0x05, 0x40, 0x6a, 0xC0}, Form: ExtFormAmdVec2, Mem: 1, Mask: true, Bcast: true, Elem: 4, Feature: ExtFeatureAVX102,
		Ref: "Intel AVX10.2 Specification 361050, VCVTTPS2IUBS (EVEX.512.MAP5.W0 6a /r)"},
	{Name: "VCVTBF162IBS", Summary: "Convert packed BF16 values to packed signed 16-bit integers, saturating to the bounded range",
		Bytes: []byte{0x62, 0x05, 0x07, 0x00, 0x69, 0xC0}, Form: ExtFormAmdVec2, Mem: 1, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel AVX10.2 Specification 361050, VCVTBF162IBS (EVEX.128.MAP5.W0 69 /r)"},
	{Name: "VCVTBF162IBS", Summary: "Convert packed BF16 values to packed signed 16-bit integers, saturating to the bounded range",
		Bytes: []byte{0x62, 0x05, 0x07, 0x20, 0x69, 0xC0}, Form: ExtFormAmdVec2, Mem: 1, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel AVX10.2 Specification 361050, VCVTBF162IBS (EVEX.256.MAP5.W0 69 /r)"},
	{Name: "VCVTBF162IBS", Summary: "Convert packed BF16 values to packed signed 16-bit integers, saturating to the bounded range",
		Bytes: []byte{0x62, 0x05, 0x07, 0x40, 0x69, 0xC0}, Form: ExtFormAmdVec2, Mem: 1, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel AVX10.2 Specification 361050, VCVTBF162IBS (EVEX.512.MAP5.W0 69 /r)"},
	{Name: "VCVTBF162IUBS", Summary: "Convert packed BF16 values to packed unsigned 16-bit integers, saturating to the bounded range",
		Bytes: []byte{0x62, 0x05, 0x07, 0x00, 0x6b, 0xC0}, Form: ExtFormAmdVec2, Mem: 1, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel AVX10.2 Specification 361050, VCVTBF162IUBS (EVEX.128.MAP5.W0 6b /r)"},
	{Name: "VCVTBF162IUBS", Summary: "Convert packed BF16 values to packed unsigned 16-bit integers, saturating to the bounded range",
		Bytes: []byte{0x62, 0x05, 0x07, 0x20, 0x6b, 0xC0}, Form: ExtFormAmdVec2, Mem: 1, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel AVX10.2 Specification 361050, VCVTBF162IUBS (EVEX.256.MAP5.W0 6b /r)"},
	{Name: "VCVTBF162IUBS", Summary: "Convert packed BF16 values to packed unsigned 16-bit integers, saturating to the bounded range",
		Bytes: []byte{0x62, 0x05, 0x07, 0x40, 0x6b, 0xC0}, Form: ExtFormAmdVec2, Mem: 1, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel AVX10.2 Specification 361050, VCVTBF162IUBS (EVEX.512.MAP5.W0 6b /r)"},
	{Name: "VCVTTBF162IBS", Summary: "Convert packed BF16 values to packed signed 16-bit integers, truncating, saturating to the bounded range",
		Bytes: []byte{0x62, 0x05, 0x07, 0x00, 0x68, 0xC0}, Form: ExtFormAmdVec2, Mem: 1, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel AVX10.2 Specification 361050, VCVTTBF162IBS (EVEX.128.MAP5.W0 68 /r)"},
	{Name: "VCVTTBF162IBS", Summary: "Convert packed BF16 values to packed signed 16-bit integers, truncating, saturating to the bounded range",
		Bytes: []byte{0x62, 0x05, 0x07, 0x20, 0x68, 0xC0}, Form: ExtFormAmdVec2, Mem: 1, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel AVX10.2 Specification 361050, VCVTTBF162IBS (EVEX.256.MAP5.W0 68 /r)"},
	{Name: "VCVTTBF162IBS", Summary: "Convert packed BF16 values to packed signed 16-bit integers, truncating, saturating to the bounded range",
		Bytes: []byte{0x62, 0x05, 0x07, 0x40, 0x68, 0xC0}, Form: ExtFormAmdVec2, Mem: 1, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel AVX10.2 Specification 361050, VCVTTBF162IBS (EVEX.512.MAP5.W0 68 /r)"},
	{Name: "VCVTTBF162IUBS", Summary: "Convert packed BF16 values to packed unsigned 16-bit integers, truncating, saturating to the bounded range",
		Bytes: []byte{0x62, 0x05, 0x07, 0x00, 0x6a, 0xC0}, Form: ExtFormAmdVec2, Mem: 1, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel AVX10.2 Specification 361050, VCVTTBF162IUBS (EVEX.128.MAP5.W0 6a /r)"},
	{Name: "VCVTTBF162IUBS", Summary: "Convert packed BF16 values to packed unsigned 16-bit integers, truncating, saturating to the bounded range",
		Bytes: []byte{0x62, 0x05, 0x07, 0x20, 0x6a, 0xC0}, Form: ExtFormAmdVec2, Mem: 1, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel AVX10.2 Specification 361050, VCVTTBF162IUBS (EVEX.256.MAP5.W0 6a /r)"},
	{Name: "VCVTTBF162IUBS", Summary: "Convert packed BF16 values to packed unsigned 16-bit integers, truncating, saturating to the bounded range",
		Bytes: []byte{0x62, 0x05, 0x07, 0x40, 0x6a, 0xC0}, Form: ExtFormAmdVec2, Mem: 1, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel AVX10.2 Specification 361050, VCVTTBF162IUBS (EVEX.512.MAP5.W0 6a /r)"},

	// The AVX10.2 two-source single-precision convert: VCVT2PS2PHX, the
	// convert that scales each packed single-precision pair by the maximum
	// exponent of the two vectors before packing it to FP16, the PS mirror
	// of the FP8 joint converts the layer already carries.  EVEX.NDS.66.
	// 0F38.W0 67 /r over the three vector lengths, the full width on all
	// three operands, the second source reading its m128, m256 or m512
	// plain with no broadcast beside it and every destination write-masked.
	// The mixed-class statements the local GNU assembler refuses
	// ("register type mismatch", measured on as 2.46.1), and no row takes a
	// rounding control.  Every golden vector below quotes the local GNU
	// assembler byte for byte.
	{Name: "VCVT2PS2PHX", Summary: "Convert two packed single-precision vectors to packed FP16 under the pairwise maximum exponent",
		Bytes: []byte{0x62, 0x02, 0x05, 0x00, 0x67, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Feature: ExtFeatureAVX102,
		Ref: "Intel AVX10.2 Specification 361050, VCVT2PS2PHX (EVEX.NDS.128.66.0F38.W0 67 /r)"},
	{Name: "VCVT2PS2PHX", Summary: "Convert two packed single-precision vectors to packed FP16 under the pairwise maximum exponent",
		Bytes: []byte{0x62, 0x02, 0x05, 0x20, 0x67, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Feature: ExtFeatureAVX102,
		Ref: "Intel AVX10.2 Specification 361050, VCVT2PS2PHX (EVEX.NDS.256.66.0F38.W0 67 /r)"},
	{Name: "VCVT2PS2PHX", Summary: "Convert two packed single-precision vectors to packed FP16 under the pairwise maximum exponent",
		Bytes: []byte{0x62, 0x02, 0x05, 0x40, 0x67, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Feature: ExtFeatureAVX102,
		Ref: "Intel AVX10.2 Specification 361050, VCVT2PS2PHX (EVEX.NDS.512.66.0F38.W0 67 /r)"},

	// The widening pair of the FP16-to-single-precision convert: VCVTPH2PSX
	// reads the half-width vector source, the Qword m64 quad at the 128-bit
	// length and the xmm and ymm full vectors above it, or one FP16 element
	// broadcast across the lanes, the .4 through .16 the row's own
	// factor names.  The toolchain's own assembler knows the F16C
	// VCVTPH2PS but not this EVEX MAP6 W0 13 spelling (measured 2026-10-29,
	// "unrecognized instruction" on go1.27.3), and the local GNU assembler
	// lays the words quoted below under -march=corei7+avx512f+avx512bw+
	// +avx512vl+avx512_fp16.  The destination takes the write mask and the
	// zeroing; the rounding decorations the binutils row's SAE flag hints
	// at are refused outright, .SAE and the four modes alike ("unknown
	// vector operation", measured the same day), so no row carries Er or Sae.
	{Name: "VCVTPH2PSX", Summary: "Convert packed FP16 values to packed single-precision values, widened exactly",
		Bytes: []byte{0x62, 0x06, 0x05, 0x00, 0x13, 0xC0}, Form: ExtFormAmdVec2Wide, Mem: 1, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel AVX10.2 Specification 361050, VCVTPH2PSX (EVEX.128.66.MAP6.W0 13 /r, half-width source)"},
	{Name: "VCVTPH2PSX", Summary: "Convert packed FP16 values to packed single-precision values, widened exactly",
		Bytes: []byte{0x62, 0x06, 0x05, 0x20, 0x13, 0xC0}, Form: ExtFormAmdVec2Wide, Mem: 1, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel AVX10.2 Specification 361050, VCVTPH2PSX (EVEX.256.66.MAP6.W0 13 /r, half-width source)"},
	{Name: "VCVTPH2PSX", Summary: "Convert packed FP16 values to packed single-precision values, widened exactly",
		Bytes: []byte{0x62, 0x06, 0x05, 0x40, 0x13, 0xC0}, Form: ExtFormAmdVec2Wide, Mem: 1, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureFP16,
		Ref: "Intel AVX10.2 Specification 361050, VCVTPH2PSX (EVEX.512.66.MAP6.W0 13 /r, half-width source)"},

	// The AVX10.2 BF16 arithmetic trio: the exponent extract, the scale and
	// the square root over packed BF16 lanes, MAP6.W0 with no mandatory
	// prefix, opcode 42 the exponent, 2C the scale and, over MAP5.W0 in the
	// 66 space beside the FP16 square root's NP row, 51 the root, three
	// register lengths each.  The sources read memory full-width and with
	// the broadcast factor beside it; every vector destination takes the
	// the explicit K write mask.  None of the three takes the embedded rounding:
	// the local GNU assembler refuses {sae} on all of them ("unknown vector
	// operation", measured 2026-10-28), and the mixed-class register
	// statements it refuses with "register type mismatch" fall to the
	// shared class gate alone.
	{Name: "VSQRTBF16", Summary: "Compute the square roots of packed BF16 values",
		Bytes: []byte{0x62, 0x05, 0x05, 0x40, 0x51, 0xC0}, Form: ExtFormAmdVec2, Mem: 1, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel AVX10.2 Specification 361050, VSQRTBF16 (EVEX.ND.512.66.MAP5.W0 51 /r)"},
	{Name: "VSQRTBF16", Summary: "Compute the square roots of packed BF16 values",
		Bytes: []byte{0x62, 0x05, 0x05, 0x20, 0x51, 0xC0}, Form: ExtFormAmdVec2, Mem: 1, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel AVX10.2 Specification 361050, VSQRTBF16 (EVEX.ND.256.66.MAP5.W0 51 /r)"},
	{Name: "VSQRTBF16", Summary: "Compute the square roots of packed BF16 values",
		Bytes: []byte{0x62, 0x05, 0x05, 0x00, 0x51, 0xC0}, Form: ExtFormAmdVec2, Mem: 1, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel AVX10.2 Specification 361050, VSQRTBF16 (EVEX.ND.128.66.MAP5.W0 51 /r)"},
	{Name: "VGETEXPBF16", Summary: "Convert packed BF16 values to the unbiased exponents as BF16 values",
		Bytes: []byte{0x62, 0x06, 0x04, 0x40, 0x42, 0xC0}, Form: ExtFormAmdVec2, Mem: 1, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel AVX10.2 Specification 361050, VGETEXPBF16 (EVEX.ND.512.NP.MAP6.W0 42 /r)"},
	{Name: "VGETEXPBF16", Summary: "Convert packed BF16 values to the unbiased exponents as BF16 values",
		Bytes: []byte{0x62, 0x06, 0x04, 0x20, 0x42, 0xC0}, Form: ExtFormAmdVec2, Mem: 1, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel AVX10.2 Specification 361050, VGETEXPBF16 (EVEX.ND.256.NP.MAP6.W0 42 /r)"},
	{Name: "VGETEXPBF16", Summary: "Convert packed BF16 values to the unbiased exponents as BF16 values",
		Bytes: []byte{0x62, 0x06, 0x04, 0x00, 0x42, 0xC0}, Form: ExtFormAmdVec2, Mem: 1, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel AVX10.2 Specification 361050, VGETEXPBF16 (EVEX.ND.128.NP.MAP6.W0 42 /r)"},
	{Name: "VSCALEFBF16", Summary: "Scale packed BF16 values by the ratio of two others",
		Bytes: []byte{0x62, 0x06, 0x04, 0x40, 0x2C, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel AVX10.2 Specification 361050, VSCALEFBF16 (EVEX.NDS.512.NP.MAP6.W0 2C /r)"},
	{Name: "VSCALEFBF16", Summary: "Scale packed BF16 values by the ratio of two others",
		Bytes: []byte{0x62, 0x06, 0x04, 0x20, 0x2C, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel AVX10.2 Specification 361050, VSCALEFBF16 (EVEX.NDS.256.NP.MAP6.W0 2C /r)"},
	{Name: "VSCALEFBF16", Summary: "Scale packed BF16 values by the ratio of two others",
		Bytes: []byte{0x62, 0x06, 0x04, 0x00, 0x2C, 0xC0}, Form: ExtFormAmdVec3, Mem: 2, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel AVX10.2 Specification 361050, VSCALEFBF16 (EVEX.NDS.128.NP.MAP6.W0 2C /r)"},
	// The AVX10.2 BF16 reciprocal and square-root estimates, NP.MAP6.W0 with
	// opcode 4C the reciprocal and 4E the square root, the no-prefix space the
	// BF16 exponent shares beside the FP16 pair's 66 rows above.  The source
	// reads memory full-width and with the broadcast factor beside it; the
	// destination takes the the explicit K write mask and no rounding.
	{Name: "VRCPBF16", Summary: "Compute the reciprocal approximations of packed BF16 values",
		Bytes: []byte{0x62, 0x06, 0x04, 0x40, 0x4C, 0xC0}, Form: ExtFormAmdVec2, Mem: 1, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel AVX10.2 Specification 361050, VRCPBF16 (EVEX.ND.512.NP.MAP6.W0 4C /r)"},
	{Name: "VRCPBF16", Summary: "Compute the reciprocal approximations of packed BF16 values",
		Bytes: []byte{0x62, 0x06, 0x04, 0x20, 0x4C, 0xC0}, Form: ExtFormAmdVec2, Mem: 1, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel AVX10.2 Specification 361050, VRCPBF16 (EVEX.ND.256.NP.MAP6.W0 4C /r)"},
	{Name: "VRCPBF16", Summary: "Compute the reciprocal approximations of packed BF16 values",
		Bytes: []byte{0x62, 0x06, 0x04, 0x00, 0x4C, 0xC0}, Form: ExtFormAmdVec2, Mem: 1, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel AVX10.2 Specification 361050, VRCPBF16 (EVEX.ND.128.NP.MAP6.W0 4C /r)"},
	{Name: "VRSQRTBF16", Summary: "Compute the reciprocal square root approximations of packed BF16 values",
		Bytes: []byte{0x62, 0x06, 0x04, 0x40, 0x4E, 0xC0}, Form: ExtFormAmdVec2, Mem: 1, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel AVX10.2 Specification 361050, VRSQRTBF16 (EVEX.ND.512.NP.MAP6.W0 4E /r)"},
	{Name: "VRSQRTBF16", Summary: "Compute the reciprocal square root approximations of packed BF16 values",
		Bytes: []byte{0x62, 0x06, 0x04, 0x20, 0x4E, 0xC0}, Form: ExtFormAmdVec2, Mem: 1, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel AVX10.2 Specification 361050, VRSQRTBF16 (EVEX.ND.256.NP.MAP6.W0 4E /r)"},
	{Name: "VRSQRTBF16", Summary: "Compute the reciprocal square root approximations of packed BF16 values",
		Bytes: []byte{0x62, 0x06, 0x04, 0x00, 0x4E, 0xC0}, Form: ExtFormAmdVec2, Mem: 1, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel AVX10.2 Specification 361050, VRSQRTBF16 (EVEX.ND.128.NP.MAP6.W0 4E /r)"},

	// The AVX10.2 BF16 imm8-control group: the class test, the rounding to
	// fraction bits, the reduction and the mantissa extraction over packed
	// BF16 lanes, the four controls the FP16 set carries one map over in
	// the F2 prefix space.  0F3A.W0 throughout: opcode 66 the class test,
	// 08 the rounding, 56 the reduction and 26 the mantissa extraction,
	// three register lengths each, the imm8 controls shared with the FP16
	// siblings and the reserved nibbles refused as they are there.  The
	// sources read memory full-width, no broadcast: the control governs the
	// lanes, the broadcast the local assembler refuses on the rounding rows
	// ("unsupported broadcast", measured 2026-10-28).  The class test keeps
	// the opmask destination and the merge mask alone the FP16 family
	// shares, its suffixed spellings carrying the m128, m256 and m512 and
	// the broadcast factor the plain mnemonic cannot name.  The suffixed words are
	// the assembler's own; it refuses the plain-memory spelling under the
	// plain name with "operand size mismatch".
	{Name: "VFPCLASSBF16", Summary: "Test packed BF16 values for the classes an imm8 mask names, into an opmask",
		Bytes: []byte{0x62, 0x03, 0x07, 0x00, 0x66, 0xC0}, Form: ExtFormAmdMask1Imm, Mask: true, Feature: ExtFeatureAVX102,
		Ref: "Intel AVX10.2 Specification 361050, VFPCLASSBF16 (EVEX.128.F2.0F3A.W0 66 /r /ib)"},
	{Name: "VFPCLASSBF16", Summary: "Test packed BF16 values for the classes an imm8 mask names, into an opmask",
		Bytes: []byte{0x62, 0x03, 0x07, 0x20, 0x66, 0xC0}, Form: ExtFormAmdMask1Imm, Mask: true, Feature: ExtFeatureAVX102,
		Ref: "Intel AVX10.2 Specification 361050, VFPCLASSBF16 (EVEX.256.F2.0F3A.W0 66 /r /ib)"},
	{Name: "VFPCLASSBF16", Summary: "Test packed BF16 values for the classes an imm8 mask names, into an opmask",
		Bytes: []byte{0x62, 0x03, 0x07, 0x40, 0x66, 0xC0}, Form: ExtFormAmdMask1Imm, Mask: true, Feature: ExtFeatureAVX102,
		Ref: "Intel AVX10.2 Specification 361050, VFPCLASSBF16 (EVEX.512.F2.0F3A.W0 66 /r /ib)"},
	{Name: "VFPCLASSBF16X", Summary: "Test 128-bit packed BF16 memory for the classes an imm8 mask names, into an opmask",
		Bytes: []byte{0x62, 0x03, 0x07, 0x00, 0x66, 0xC0}, Form: ExtFormAmdMask1Imm, Mem: 2, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel AVX10.2 Specification 361050, VFPCLASSBF16 (EVEX.128.F2.0F3A.W0 66 /r /ib, m128 source, the length-suffixed spelling)"},
	{Name: "VFPCLASSBF16Y", Summary: "Test 256-bit packed BF16 memory for the classes an imm8 mask names, into an opmask",
		Bytes: []byte{0x62, 0x03, 0x07, 0x20, 0x66, 0xC0}, Form: ExtFormAmdMask1Imm, Mem: 2, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel AVX10.2 Specification 361050, VFPCLASSBF16 (EVEX.256.F2.0F3A.W0 66 /r /ib, m256 source, the length-suffixed spelling)"},
	{Name: "VFPCLASSBF16Z", Summary: "Test 512-bit packed BF16 memory for the classes an imm8 mask names, into an opmask",
		Bytes: []byte{0x62, 0x03, 0x07, 0x40, 0x66, 0xC0}, Form: ExtFormAmdMask1Imm, Mem: 2, Mask: true, Bcast: true, Elem: 2, Feature: ExtFeatureAVX102,
		Ref: "Intel AVX10.2 Specification 361050, VFPCLASSBF16 (EVEX.512.F2.0F3A.W0 66 /r /ib, m512 source, the length-suffixed spelling)"},
	{Name: "VRNDSCALEBF16", Summary: "Round packed BF16 values to imm8 fraction bits under an imm8 round control",
		Bytes: []byte{0x62, 0x03, 0x07, 0x40, 0x08, 0xC0}, Form: ExtFormAmdVec2Imm, Mem: 2, Mask: true, Imm8: ExtImm8ScaleRound, Feature: ExtFeatureAVX102,
		Ref: "Intel AVX10.2 Specification 361050, VRNDSCALEBF16 (EVEX.512.F2.0F3A.W0 08 /r /ib)"},
	{Name: "VRNDSCALEBF16", Summary: "Round packed BF16 values to imm8 fraction bits under an imm8 round control",
		Bytes: []byte{0x62, 0x03, 0x07, 0x20, 0x08, 0xC0}, Form: ExtFormAmdVec2Imm, Mem: 2, Mask: true, Imm8: ExtImm8ScaleRound, Feature: ExtFeatureAVX102,
		Ref: "Intel AVX10.2 Specification 361050, VRNDSCALEBF16 (EVEX.256.F2.0F3A.W0 08 /r /ib)"},
	{Name: "VRNDSCALEBF16", Summary: "Round packed BF16 values to imm8 fraction bits under an imm8 round control",
		Bytes: []byte{0x62, 0x03, 0x07, 0x00, 0x08, 0xC0}, Form: ExtFormAmdVec2Imm, Mem: 2, Mask: true, Imm8: ExtImm8ScaleRound, Feature: ExtFeatureAVX102,
		Ref: "Intel AVX10.2 Specification 361050, VRNDSCALEBF16 (EVEX.128.F2.0F3A.W0 08 /r /ib)"},
	{Name: "VREDUCEBF16", Summary: "Reduce packed BF16 values by imm8 fraction bits under an imm8 round control",
		Bytes: []byte{0x62, 0x03, 0x07, 0x40, 0x56, 0xC0}, Form: ExtFormAmdVec2Imm, Mem: 2, Mask: true, Imm8: ExtImm8ScaleRound, Feature: ExtFeatureAVX102,
		Ref: "Intel AVX10.2 Specification 361050, VREDUCEBF16 (EVEX.512.F2.0F3A.W0 56 /r /ib)"},
	{Name: "VREDUCEBF16", Summary: "Reduce packed BF16 values by imm8 fraction bits under an imm8 round control",
		Bytes: []byte{0x62, 0x03, 0x07, 0x20, 0x56, 0xC0}, Form: ExtFormAmdVec2Imm, Mem: 2, Mask: true, Imm8: ExtImm8ScaleRound, Feature: ExtFeatureAVX102,
		Ref: "Intel AVX10.2 Specification 361050, VREDUCEBF16 (EVEX.256.F2.0F3A.W0 56 /r /ib)"},
	{Name: "VREDUCEBF16", Summary: "Reduce packed BF16 values by imm8 fraction bits under an imm8 round control",
		Bytes: []byte{0x62, 0x03, 0x07, 0x00, 0x56, 0xC0}, Form: ExtFormAmdVec2Imm, Mem: 2, Mask: true, Imm8: ExtImm8ScaleRound, Feature: ExtFeatureAVX102,
		Ref: "Intel AVX10.2 Specification 361050, VREDUCEBF16 (EVEX.128.F2.0F3A.W0 56 /r /ib)"},
	{Name: "VGETMANTBF16", Summary: "Extract the normalised mantissas of packed BF16 values under an imm8 control",
		Bytes: []byte{0x62, 0x03, 0x07, 0x40, 0x26, 0xC0}, Form: ExtFormAmdVec2Imm, Mem: 2, Mask: true, Imm8: ExtImm8GetMant, Feature: ExtFeatureAVX102,
		Ref: "Intel AVX10.2 Specification 361050, VGETMANTBF16 (EVEX.512.F2.0F3A.W0 26 /r /ib)"},
	{Name: "VGETMANTBF16", Summary: "Extract the normalised mantissas of packed BF16 values under an imm8 control",
		Bytes: []byte{0x62, 0x03, 0x07, 0x20, 0x26, 0xC0}, Form: ExtFormAmdVec2Imm, Mem: 2, Mask: true, Imm8: ExtImm8GetMant, Feature: ExtFeatureAVX102,
		Ref: "Intel AVX10.2 Specification 361050, VGETMANTBF16 (EVEX.256.F2.0F3A.W0 26 /r /ib)"},
	{Name: "VGETMANTBF16", Summary: "Extract the normalised mantissas of packed BF16 values under an imm8 control",
		Bytes: []byte{0x62, 0x03, 0x07, 0x00, 0x26, 0xC0}, Form: ExtFormAmdVec2Imm, Mem: 2, Mask: true, Imm8: ExtImm8GetMant, Feature: ExtFeatureAVX102,
		Ref: "Intel AVX10.2 Specification 361050, VGETMANTBF16 (EVEX.128.F2.0F3A.W0 26 /r /ib)"},
}

// amd64ExtRows indexes the extension registry by mnemonic, in table order,
// the candidate list the plain-spelling probe walks: one mnemonic registers
// a row per governing length, and the probe asks which of them a statement's
// spelling fits.
var amd64ExtRows = func() map[string][]ExtInstr {
	m := make(map[string][]ExtInstr)
	for _, in := range amd64Extensions {
		m[in.Name] = append(m[in.Name], in)
	}
	return m
}()

// Amd64ExtRowClass names the governing vector class of one registry row,
// the length its own template encodes: VEX.L for the C4 rows, EVEX.L'L for
// the 62 ones.  The render pass and the plain-spelling probe both read the
// class off the row, so the reading lives here once.
func Amd64ExtRowClass(in ExtInstr) ExtOperandKind {
	if in.Vex {
		return amd64VexLengthClass(in.Bytes)
	}
	return amd64LengthClass(in.Bytes)
}

// Amd64ExtApxMnemonic reports whether the extension layer registers one of
// the APX flag-suppressed scalar forms under the mnemonic, the predicate the
// encoder mirror (asm.Encodable) consults when a .NF spelling arrives: the
// dotted statement is encodable exactly when its base names an APX row,
// whatever the scalar paths make of the bare name alone.
func Amd64ExtApxMnemonic(mnem string) bool {
	for _, in := range amd64ExtRows[strings.ToUpper(mnem)] {
		if in.Form.AmdApx() {
			return true
		}
	}
	return false
}

// Amd64ExtApxArity reports whether the extension layer registers an APX
// scalar row of the mnemonic that takes n operands.  The plain
// new-data-destination forms are undotted statements the generated
// table's operand counts do not describe, and the registry's rows answer
// for the wider shapes; the check names the row's arity, the same one
// the encoder's resolution walks on.
func Amd64ExtApxArity(mnem string, n int) bool {
	for _, in := range amd64ExtRows[strings.ToUpper(mnem)] {
		if in.Form.AmdApx() && in.Form.Arity() == n {
			return true
		}
	}
	return false
}

// Amd64ExtPlainAmbiguous reports whether the plain mnemonic's statement
// under-determines its row: another row of the name, one encoding a
// different governing length, accepts the same register shape with the
// memory position read as the register it takes beside the memory, so the
// statement's registers cannot name the row and the memory operand alone
// carries the length the suffix must spell.  A row whose template equals
// the resolved row's is its suffixed twin and a row of the same governing
// length is its VEX or EVEX twin, the same word over the other escape:
// neither is an ambiguity the suffix names.  The GNU assembler 2.46.1
// refuses the ambiguous plain memory spelling outright (vcvtdq2ph
// 0x10(%rcx),%xmm2 answered "operand size mismatch for `vcvtdq2ph'" at
// every length the family spells, measured 2026-10-21), and both
// consumers of this probe narrow to that verdict: the assembler's gate
// refuses the statement the oracle refuses, and the render pass spells the
// suffixed name the registry carries for the word's own row.
func Amd64ExtPlainAmbiguous(name string, resolved ExtInstr, ops []ExtOperand) bool {
	memPos := -1
	for i, op := range ops {
		if op.Kind == ExtMem {
			memPos = i
			break
		}
	}
	if memPos < 0 {
		return false
	}
	if ops[memPos].Broadcast {
		// The broadcast factor marker names the lane count, which names the row:
		// the GNU assembler takes the plain broadcast spellings the marker
		// disambiguates (vcvtph2bf8 0x2(%rcx){1to8},%xmm2 accepted beside
		// its {1to16} twin, measured on as 2.46.1).
		return false
	}
	// The probe walks the caller's operand list in place: each attempt
	// swaps the memory position for the candidate's probe register, encodes
	// and swaps it back, so the walk allocates no buffer of its own and the
	// list keeps its contents at every return.  No path of the probe holds
	// the slice past a call or writes into it, and the callers hand in the
	// statement's own operands, read back only after the predicate returns.
	witness := ops[memPos]
	for _, other := range amd64ExtRows[name] {
		if other.Form.Arity() != len(ops) {
			continue
		}
		if string(other.Bytes) == string(resolved.Bytes) {
			continue
		}
		if Amd64ExtRowClass(other) == Amd64ExtRowClass(resolved) &&
			other.Bytes[2]&0x80 == resolved.Bytes[2]&0x80 {
			continue
		}
		if other.Form == ExtFormAmdVecGprVec {
			// The integer converts take no probe: the axis their rows
			// differ on is W, not the governing length, and their memory
			// position is the general-register slot beside the vvvv
			// source, so a swap would only ever land the W twin's
			// register form.  The plain memory statement resolves to the
			// W0 row and the GNU assembler lays the dword word down for
			// it; the W1 word carries the Q companion the registry holds.
			continue
		}
		reg := amd64ExtProbeRegister(other)
		ops[memPos] = reg
		_, err := other.encodeAmd64Probed(ops, true)
		ops[memPos] = witness
		if err == nil {
			return true
		}
	}
	return false
}

// amd64ExtProbeRegister names the register operand one row's memory position
// takes beside the memory, the probe of the plain statement's ambiguity:
// the vector of the row's governing class on the vector positions.
func amd64ExtProbeRegister(in ExtInstr) ExtOperand {
	switch Amd64ExtRowClass(in) {
	case ExtYMM:
		return ExtYmm(9)
	case ExtZMM:
		return ExtZmm(9)
	}
	return ExtXmm(9)
}
