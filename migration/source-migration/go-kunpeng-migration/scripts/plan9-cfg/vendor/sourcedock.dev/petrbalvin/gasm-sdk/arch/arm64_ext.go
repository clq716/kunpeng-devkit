// Copyright (c) 2026 Petr Balvín <opensource@petrbalvin.org> (https://petrbalvin.org)
// SPDX-License-Identifier: BSD-3-Clause

// This file carries the extended-instruction layer: instructions the Go
// toolchain does not know at all, described as data and validated against
// golden vectors from the Arm Architecture Reference Manual rather than
// against the toolchain.  It sits beside the generated tables, never inside
// them: arch/arm64_gen.go stays untouched, and Extensions returns the layer
// per architecture; the amd64 side of the layer lives in amd64_ext.go and
// attaches through the same door.
//
// The first entries are the arm64 SVE and SVE2 integer add/subtract/multiply
// family (twenty-three forms over four word shapes) and the SVE and SVE2.1
// predicate family (logical operations, breaks, permutations, tests, the
// first-fault register group and the while compares).  The encodings are
// transcribed from the manual and cross-checked against the Go toolchain's
// generated encoding table and corpus; the golden vectors in
// arm64_ext_test.go pin the bytes.

package arch

import "fmt"
import "math"
import "math/bits"
import "strconv"
import "strings"

// ExtOperandKind classifies one operand of an extended instruction.
type ExtOperandKind uint8

// Operand kinds.
const (
	ExtZReg ExtOperandKind = iota // scalable vector register Z0-Z31
	ExtPReg                       // predicate register P0-P15
	ExtImm                        // immediate
	// The amd64 layer's register kinds.
	ExtXMM  // 128-bit vector register XMM0-XMM31
	ExtYMM  // 256-bit vector register YMM0-YMM31
	ExtZMM  // 512-bit vector register ZMM0-ZMM31
	ExtKReg // opmask register K0-K7
	ExtR32  // 32-bit general register EAX-R15D
	ExtR64  // 64-bit general register RAX-R15
	ExtR16  // 16-bit general register AX-R15W
	ExtMem  // base-relative memory operand, 4660(R8) style
	// The arm64 layer's general and counter registers.
	ExtGReg // general register R0-R30, ZR and RSP through the Reg31 marker
	// Predicate-as-counter register.  The classes that write one name PN8-PN15,
	// the ones that only read one (PCNTP's vector-length form) the whole
	// PN0-PN15 bank; the kind itself carries the number either way.
	ExtPNReg
	ExtVReg // 128-bit SIMD register V0-V31, the scalar lanes of Z0-Z31
	// ExtSveMem is the arm64 gather/scatter memory operand, the parenthesised
	// register pair or immediate-offset base the SVE loads and stores address
	// through: (R6)(R14), (Z23.D<<1)(R24), (Z4.S.UXTW)(R3), 6(Z7.S).
	ExtSveMem
	// ExtFImm is the arm64 floating-point immediate, the $(1.0) constants the
	// SVE FP immediate classes carry: the value rides Imm as its IEEE 754
	// double bits.
	ExtFImm
)

// String returns a short label for the kind.
func (k ExtOperandKind) String() string {
	switch k {
	case ExtZReg:
		return "scalable vector register"
	case ExtPReg:
		return "predicate register"
	case ExtImm:
		return "immediate"
	case ExtXMM:
		return "XMM register"
	case ExtYMM:
		return "YMM register"
	case ExtZMM:
		return "ZMM register"
	case ExtKReg:
		return "opmask register"
	case ExtR32:
		return "32-bit general register"
	case ExtR64:
		return "64-bit general register"
	case ExtR16:
		return "16-bit general register"
	case ExtMem:
		return "memory operand"
	case ExtGReg:
		return "general register"
	case ExtPNReg:
		return "predicate-as-counter register"
	case ExtVReg:
		return "SIMD register"
	case ExtSveMem:
		return "SVE memory operand"
	case ExtFImm:
		return "floating-point immediate"
	default:
		return "operand"
	}
}

// ExtArrangement is the element-size suffix a scalable vector operand
// carries: .B, .H, .S, .D or .Q.  ExtArrNone means the operand is written
// bare, which the SVE forms in this layer reject.
type ExtArrangement uint8

// Arrangements, widest last.
const (
	ExtArrNone ExtArrangement = iota
	ExtArrB                   // 8-bit elements
	ExtArrH                   // 16-bit elements
	ExtArrS                   // 32-bit elements
	ExtArrD                   // 64-bit elements
	ExtArrQ                   // 128-bit elements
)

// The arrangement sets the shared-size rows carry in ExtInstr.Arrs.
const (
	extArrsHD  uint8 = 1<<ExtArrH | 1<<ExtArrS | 1<<ExtArrD
	extArrsSD  uint8 = 1<<ExtArrS | 1<<ExtArrD
	extArrsBHS uint8 = 1<<ExtArrB | 1<<ExtArrH | 1<<ExtArrS
)

// String returns the assembler suffix, with the leading dot.
func (a ExtArrangement) String() string {
	switch a {
	case ExtArrB:
		return ".B"
	case ExtArrH:
		return ".H"
	case ExtArrS:
		return ".S"
	case ExtArrD:
		return ".D"
	case ExtArrQ:
		return ".Q"
	default:
		return ""
	}
}

// Width returns the byte width of one element under the arrangement.
func (a ExtArrangement) Width() int {
	switch a {
	case ExtArrB:
		return 1
	case ExtArrH:
		return 2
	case ExtArrS:
		return 4
	case ExtArrD:
		return 8
	case ExtArrQ:
		return 16
	default:
		return 0
	}
}

// elemBits returns the arrangement's element size in bits, the scale the
// shift-immediate classes encode their amounts against.
func (a ExtArrangement) elemBits() int {
	return a.Width() * 8
}

// sizeBits maps the arrangement onto the two-bit size field the integer SVE
// classes carry at bits 23..22: 00=B, 01=H, 10=S, 11=D.  ok is false for the
// arrangements no such class accepts (.Q and the bare spelling).
func (a ExtArrangement) sizeBits() (uint32, bool) {
	switch a {
	case ExtArrB, ExtArrH, ExtArrS, ExtArrD:
		return uint32(a) - 1, true
	default:
		return 0, false
	}
}

// ExtQualifier is the predicate qualifier spelled after the slash.
type ExtQualifier uint8

// Predicate qualifiers.
const (
	ExtQualNone    ExtQualifier = iota // bare Pn (non-predicating position)
	ExtQualMerging                     // /M, inactive lanes keep the destination
	ExtQualZeroing                     // /Z, inactive lanes become zero
	ExtQualAny                         // metadata only: the row takes /M or /Z
)

// String returns the assembler spelling, with the leading slash.
func (q ExtQualifier) String() string {
	switch q {
	case ExtQualMerging:
		return "/M"
	case ExtQualZeroing:
		return "/Z"
	default:
		return ""
	}
}

// qualifierWord names a qualifier the long way, for the diagnostics that
// spell it out instead of using the slash form.
func qualifierWord(q ExtQualifier) string {
	switch q {
	case ExtQualMerging:
		return "merging"
	case ExtQualZeroing:
		return "zeroing"
	default:
		return ""
	}
}

// ExtOperand is one operand of an extended instruction, already resolved to
// its pieces: a register with its arrangement and qualifier, or an immediate
// with its optional left shift.  The assembler's future hook constructs these
// from the parsed statement; Encode consumes them.
type ExtOperand struct {
	Kind ExtOperandKind
	// Reg is the register number (Z: 0..31, P: 0..15, R: 0..30, PN: 8..15);
	// under ExtMem it is the base general register, 0..15.
	Reg  int
	Arr  ExtArrangement // element-size suffix; ExtArrNone when bare
	Qual ExtQualifier   // predicate qualifier; ExtQualNone elsewhere
	// Imm is the immediate value under ExtImm; under ExtMem it is the
	// signed displacement the base carries.
	Imm int64
	// Shift carries the LSL amount an immediate form shifts the constant by
	// before use (0 or 8 in the SVE add/subtract immediate class).  HasShift
	// separates a spelled shift (validated as written) from an unshifted
	// operand (the encoder may derive the sh bit from the value).
	Shift    int
	HasShift bool
	// Broadcast spells the broadcast factor on an amd64 memory operand: the
	// base-relative location holds one element the hardware splats across
	// every lane of the destination, which the encoder lays down as EVEX.b.
	// Only the memory positions of the entries that carry Bcast accept it.
	Broadcast bool
	// BcastN carries the factor N the broadcast factor spelling named, zero where the
	// spelling named none: the .BCST suffix and the programmatic constructor
	// name no factor, and the encoder then takes the row's own.  A spelled
	// factor must equal the row's element count, the memory width the plain
	// spelling reads divided by Elem; GNU as 2.46.1 refuses every other
	// factor over the layer's broadcast rows ("unsupported broadcast for
	// `vaddph'", measured at every destination width), the spelled factor
	// resolving the row where several lengths share the destination class.
	// The arm64 entries all carry the zero value.
	BcastN int
	// Index and Scale spell the scaled index of an amd64 memory operand,
	// the SIB byte's shape: base plus index times scale.  Scale carries the
	// byte multiplier 1, 2, 4 or 8, and HasIndex separates a spelled index
	// from the plain base-plus-displacement operand.  The index is a
	// general register 0..15, and RSP is no index.
	Index    int
	Scale    int
	HasIndex bool
	// Mask spells the write mask of an amd64 EVEX destination, the explicit K
	// operand: only the masked lanes take the result.
	// HasMask separates a spelled mask from the unmasked destination, and
	// K0 never masks, so the register runs 1..7.  Only the packed
	// destinations of the entries that carry Mask accept it.
	Mask    int
	HasMask bool
	// Zeroing spells the .Z tail beside a write mask: the inactive
	// lanes become zero instead of keeping the destination.  It is valid
	// only together with a spelled mask.
	Zeroing bool
	// Reg31 names how the thirty-first general-register slot was spelled on
	// an arm64 ExtGReg operand, and on the general register of an arm64
	// ExtSveMem operand: the zero register ZR or the stack pointer RSP.
	// Both encode as 31 in the five-bit register fields, and the forms of
	// this layer accept one spelling or the other, never a plain R31, so
	// the marker carries the distinction into the diagnostics.  One marker
	// rides per operand: when both parenthesised registers of a memory
	// operand carry a thirty-first spelling, the second's wins the field.
	Reg31 uint8 // 0 = a register 0..30, 1 = ZR, 2 = RSP
	// The arm64 gather/scatter memory operand (Kind ExtSveMem) carries its
	// addressing in these fields beside Reg, Arr, Imm, Shift and Reg31: the
	// first parenthesised register in Reg (general or scalable vector, told
	// apart by BaseVec, its element size in Arr), the optional UXTW or SXTW
	// extension in Extend, the <<s scale in Shift, the second parenthesised
	// register in Off (-1 when the operand carries no second parenthesis)
	// and the byte displacement of the immediate-offset spellings in Imm.
	BaseVec bool  // the first parenthesis spells a Z register
	Extend  uint8 // 0 = none, 1 = UXTW, 2 = SXTW
	Off     int   // the second parenthesis's register, -1 when absent
	// Round spells the rounding decoration of an amd64 EVEX destination, the
	// .SAE and .RNE through .RTZ spellings: EVEX.b selects the
	// rounding context and EVEX.RC, the L'L bits it replaces, the mode.  Only
	// the destinations of the entries that carry Er or Sae accept it.  The
	// arm64 entries all carry the zero value.
	Round ExtRounding
	// NoFlags spells the APX flag suppression, the .NF suffix the scalar
	// integer statements carry: EVEX.NF set, the instruction reads the flags
	// it would write and leaves them alone.  Only the destination operand of
	// an ExtFormAmdApx* row carries it, and every APX destination demands
	// it, the suffix being the row's identity rather than a decoration the
	// word may drop.  The arm64 entries all carry the zero value.
	NoFlags bool
	// List carries the register count of a multi-vector list operand, the
	// [Z13.B, Z14.B, Z15.B] shape of the SVE LD2-LD4 and ST2-ST4
	// multiple-structure loads and stores and the [Z24.B-Z27.B] range lists
	// of the SME2 multi-vector loads and stores: consecutive registers under
	// one arrangement, of which the encoding carries the first alone.  A
	// list of one register carries 0, and the amd64 operands never more.
	List int
	// OffVec records that the second parenthesised register of an arm64
	// gather/scatter memory operand spells a scalable vector, the (R6)(Z7.S)
	// shape of the non-temporal loads and stores, beside Off's register
	// number and OffArr's element size.  The general second parenthesis and
	// every amd64 operand keep it zero.
	OffVec bool
	// OffArr is the element size of the vector second parenthesis above;
	// ExtArrNone when OffVec is zero.
	OffArr ExtArrangement
	// VLScaled records that the memory operand was spelled through the
	// vector-length scale, the (±VL*n)(Rn|SP) shape of the SVE loads and
	// stores, rather than through a register pair or an immediate: the zero
	// multiplier, (VL*0), reads the same Reg, Off and Imm fields as the
	// register pair (R0), so the marker alone separates the two spellings.
	// The register-pair addressing rows refuse an operand that carries it,
	// the VL-scaled rows and the spill forms take it with or without, and
	// the zero value spells no scale, which every other kind and mode keeps.
	// The amd64 operands keep it zero.
	VLScaled bool
	// Lane spells the element index of an indexed operand, the [1] of
	// Z27.Q[1] and PN11[1]: the SVE2.1 indexed copy forms select their lane
	// with it.  HasLane separates a spelled index from the plain register,
	// which the encoder rejects where the class demands one.
	Lane    int
	HasLane bool
}

// ExtVector builds a scalable vector operand, ADD Z1.S style.
func ExtVector(reg int, arr ExtArrangement) ExtOperand {
	return ExtOperand{Kind: ExtZReg, Reg: reg, Arr: arr}
}

// ExtPredicate builds a predicate operand with its qualifier, P0/M style.
func ExtPredicate(reg int, qual ExtQualifier) ExtOperand {
	return ExtOperand{Kind: ExtPReg, Reg: reg, Qual: qual}
}

// ExtPredicateSized builds a predicate operand carrying an element-size
// suffix, P4.B style.
func ExtPredicateSized(reg int, arr ExtArrangement) ExtOperand {
	return ExtOperand{Kind: ExtPReg, Reg: reg, Arr: arr}
}

// ExtCounterPredicate builds a predicate-as-counter operand, PN14.S style.
// The counter classes that write one (PTRUE's and the while compares'
// destination) run PN8-PN15, the convention the toolchain's generated table
// and corpus use for their three-bit field; a class that only reads one,
// PCNTP's vector-length form, takes the whole PN0-PN15 bank.  Each encoder
// names the range its own class holds.
func ExtCounterPredicate(reg int, arr ExtArrangement) ExtOperand {
	return ExtOperand{Kind: ExtPNReg, Reg: reg, Arr: arr}
}

// ExtGeneral builds a general register operand, R2 style.
func ExtGeneral(reg int) ExtOperand {
	return ExtOperand{Kind: ExtGReg, Reg: reg}
}

// ExtZeroRegister builds the zero-register operand, ZR: the thirty-first
// general-register slot in its zero spelling.
func ExtZeroRegister() ExtOperand {
	return ExtOperand{Kind: ExtGReg, Reg: 31, Reg31: 1}
}

// ExtStackPointer builds the stack-pointer operand, RSP: the thirty-first
// general-register slot in its stack-pointer spelling.
func ExtStackPointer() ExtOperand {
	return ExtOperand{Kind: ExtGReg, Reg: 31, Reg31: 2}
}

// ExtSIMD builds a 128-bit SIMD register operand, V2 style: the low lanes of
// the scalable vector register of the same number, the scalar destination the
// SVE reductions and inserts write.
func ExtSIMD(reg int) ExtOperand {
	return ExtOperand{Kind: ExtVReg, Reg: reg}
}

// ExtSveMemPair builds the two-general-register gather/scatter memory
// operand, (R21)(R7) style, with the optionals scale Shift the <<s suffix
// spells and RSP the second parenthesis's stack-pointer spelling.
func ExtSveMemPair(base, shift, off int, sp bool) ExtOperand {
	op := ExtOperand{Kind: ExtSveMem, Reg: base, Shift: shift, Off: off}
	if sp {
		op.Off, op.Reg31 = 31, 2
	}
	return op
}

// ExtSveMemVector builds the vector-register gather/scatter memory operand,
// (Z23.D<<1)(R24) style: the base is a scalable vector of the given element
// size, optionally shifted, with the general offset register in off (-1 when
// the operand carries no second parenthesis).
func ExtSveMemVector(base int, arr ExtArrangement, shift, off int) ExtOperand {
	return ExtOperand{Kind: ExtSveMem, Reg: base, Arr: arr, Shift: shift, Off: off, BaseVec: true}
}

// ExtSveMemExtended builds the extended 32-bit-offset gather/scatter memory
// operand, (Z4.S.UXTW<<1)(R3) style: the base is a .S vector whose offsets
// the UXTW or SXTW extension widens, with the general offset register in off.
func ExtSveMemExtended(base int, sxtw bool, shift, off int) ExtOperand {
	op := ExtSveMemVector(base, ExtArrS, shift, off)
	op.Extend = 1
	if sxtw {
		op.Extend = 2
	}
	return op
}

// ExtSveMemImmediate builds the immediate-offset gather/scatter memory
// operand, 6(Z7.S) style: the byte displacement rides Imm, the vector base
// carries the element size, and the encoder scales the displacement by the
// access size into the five-bit immediate field.
func ExtSveMemImmediate(base int, arr ExtArrangement, disp int64) ExtOperand {
	return ExtOperand{Kind: ExtSveMem, Reg: base, Arr: arr, Imm: disp, Off: -1, BaseVec: true}
}

// ExtImmediate builds an unshifted immediate operand.
func ExtImmediate(v int64) ExtOperand {
	return ExtOperand{Kind: ExtImm, Imm: v}
}

// ExtFloat builds a floating-point immediate operand, $(1.0) style: the
// value rides Imm as its IEEE 754 double bits, and Float reads it back.
func ExtFloat(v float64) ExtOperand {
	return ExtOperand{Kind: ExtFImm, Imm: int64(math.Float64bits(v))}
}

// Float returns the operand's floating-point value under ExtFImm.
func (op ExtOperand) Float() float64 {
	return math.Float64frombits(uint64(op.Imm))
}

// ExtShiftedImmediate builds an immediate operand with a spelled LSL amount.
func ExtShiftedImmediate(v int64, shift int) ExtOperand {
	return ExtOperand{Kind: ExtImm, Imm: v, Shift: shift, HasShift: true}
}

// ExtMemory builds a base-relative memory operand, 4660(R8) style: the base
// is a 64-bit general register number, 0..15, and the displacement rides the
// ModR/M disp8 or disp32 form the encoder picks.  No index register and no
// scale: the base-plus-displacement shape alone.
func ExtMemory(base int, disp int64) ExtOperand {
	return ExtOperand{Kind: ExtMem, Reg: base, Imm: disp}
}

// ExtBroadcast builds the broadcast factor spelling of a base-relative memory
// operand, the amd64 packed forms' m16bcst shape: the base is a 64-bit general
// register number, 0..15, the displacement keeps the plain ModR/M semantics,
// and the encoder sets EVEX.b so the single element splats across the lanes.
func ExtBroadcast(base int, disp int64) ExtOperand {
	return ExtOperand{Kind: ExtMem, Reg: base, Imm: disp, Broadcast: true}
}

// ExtScaledMemory builds the base-plus-scaled-index memory operand, the amd64
// SIB shape: the base and the index are 64-bit general register numbers,
// 0..15, the scale is the byte multiplier 1, 2, 4 or 8, and the displacement
// keeps the plain ModR/M disp8 or disp32 semantics.
func ExtScaledMemory(base, index, scale int, disp int64) ExtOperand {
	return ExtOperand{Kind: ExtMem, Reg: base, Imm: disp, Index: index, Scale: scale, HasIndex: true}
}

// ExtField is one named field of the 32-bit encoding word: a bit offset from
// the least significant end and the field's width.
type ExtField struct {
	Off   uint8
	Width uint8
}

// extMask returns the field's bits as a mask.
func extMask(f ExtField) uint32 {
	return ^uint32(0) >> (32 - f.Width)
}

// extSet writes v into the field of word, clear-then-set: the field's bits
// leave the word before the value is laid down, so a template bit sitting
// inside an operand field can never leak into the encoded operand.  A row
// whose own class bits fall inside a field the encoder writes narrows the
// field it writes instead, leaving the class bit to the template.
func extSet(word uint32, f ExtField, v uint32) uint32 {
	return (word &^ (extMask(f) << f.Off)) | (v&extMask(f))<<f.Off
}

// The fields the SVE integer classes use.  The 5-bit register fields are
// named after their role in the three-vector class; the predicated class
// reuses extFieldRn for its Zm operand and extFieldPg for the governing
// predicate, which that class narrows to three bits (P0-P7).
//
// The predicate classes place their operands in the same neighbourhood:
// Pd in a four-bit field at bit 0, the governing predicate either narrow
// (three bits, P0-P7) or wide (four bits, P0-P15) at bit 10, the first
// source predicate in the four-bit slot at bit 5, and Pm in a four-bit
// field at bit 16.  The general registers of the while-compare class use
// the five-bit Rm slot at bit 16.
var (
	extFieldRd     = ExtField{0, 5}  // destination (Zd or Zdn)
	extFieldRn     = ExtField{5, 5}  // first source (Zn, or Zm in the predicated class)
	extFieldRm     = ExtField{16, 5} // second source (Zm in the three-vector class)
	extFieldPg     = ExtField{10, 3} // governing predicate P0-P7 (predicated class)
	extFieldImm8   = ExtField{5, 8}  // the immediate, bits 12..5
	extFieldSh     = ExtField{13, 1} // the shift flag: 1 means LSL #8
	extSizeBHSD    = ExtField{22, 2} // element-size field of every class here, bits 23..22
	extFieldPd     = ExtField{0, 4}  // predicate destination P0-P15
	extFieldPn     = ExtField{5, 5}  // predicate source slot P0-P15 (bit 4 unused here)
	extFieldPgN    = ExtField{10, 3} // narrow governing predicate P0-P7
	extFieldPgW    = ExtField{10, 4} // wide governing predicate P0-P15
	extFieldPm     = ExtField{16, 4} // predicate source P0-P15
	extFieldPnc    = ExtField{0, 3}  // predicate-as-counter destination PN8-PN15, field holds reg-8
	extFieldPn4    = ExtField{5, 4}  // predicate source P0-P15 at bits 8..5 (counter family)
	extFieldPnVL   = ExtField{5, 4}  // the PN register number 0..15 at bits 8..5; template bit 9 marks predicate-as-counter
	extFieldPdPair = ExtField{1, 3}  // the even pair base of the two-destination while class at bits 3..1; template bits 4 and 0 are class bits
	extFieldPdLow3 = ExtField{0, 3}  // the counter-predicate destination of the VL-multiplied while as reg-8; the row's op bit 3 completes it
	extFieldImm6   = ExtField{5, 6}  // the signed imm6 of the vector-length arithmetic
	// The tsz:imm3 shift-immediate fields: the amount rides a 5..7-bit
	// integer C, split imm3 (the low three bits), a two-bit tsz chunk and
	// a one- or two-bit tsz top.  The three-vector classes split into
	// bits 18..16, 20..19 and 22; the predicated class into bits 7..5,
	// 9..8 and 23..22.  The tsz chunks are the arrangement's own spelling
	// and stand in for the size field these classes do not carry.
	extFieldImm3T16 = ExtField{16, 3} // the low three bits of C, three-vector classes
	extFieldTszM19  = ExtField{19, 2} // the middle tsz chunk of the three-vector classes
	extFieldTszH22  = ExtField{22, 1} // the top tsz bit of the three-vector classes
	extFieldImm3T5  = ExtField{5, 3}  // the low three bits of C, predicated class
	extFieldTszM8   = ExtField{8, 2}  // the middle tsz chunk of the predicated class
	extFieldTszH22W = ExtField{22, 2} // the top tsz chunk of the predicated class
	extFieldImm4T16 = ExtField{16, 4} // the imm4 of the dual-register narrowing shifts
	extFieldImm4    = ExtField{16, 4} // the four-bit VL multiplier of the scalar+VL modes
	extFieldImm6Rm  = ExtField{16, 6} // the six-bit immediate at 21..16, the imm6 scalar-base and VL modes
	extFieldPrfop   = ExtField{0, 4}  // the prefetch operation, SVE prefetch classes
)

// ExtForm enumerates the operand shapes the extension layer defines, in Plan
// 9 order (sources first, destination last).  A destructive SVE operand is
// written once, in destination position: the encoding carries no second copy.
type ExtForm uint8

// Operand shapes.
const (
	// ExtFormVectors is the unpredicated three-vector form, the SVE integer
	// add/subtract (unpredicated) class: ADD Z0.S, Z1.S, Z2.S computes
	// Z0 = Z1 + Z2.  Operands: Zn, Zm, Zd, the first source riding the
	// first-source slot; a row that locks its arrangement bakes the size
	// bits into the word and writes no size field.
	ExtFormVectors ExtForm = iota
	// ExtFormPredicated is the governed destructive form, the SVE integer
	// add/subtract vectors (predicated) class: ADD Z1.S, P0/M, Z0.S computes
	// Z0 = Z0 + Z1 for the active lanes.  Operands: Zm, Pg/M, Zdn.  The
	// governing predicate is a 3-bit field, so only P0-P7 encode here, and
	// the class takes the merging qualifier alone: a zeroing form would need
	// a MOVPRFX expansion, which one data word cannot carry.
	ExtFormPredicated
	// ExtFormImmediate is the add/subtract immediate form, the SVE integer
	// add/subtract (immediate) class: ADD $255, Z0.S computes
	// Z0 = Z0 + 255.  Operands: imm{, LSL #8}, Zdn.  The constant is an
	// unsigned imm8, optionally shifted left by 8 bits; a bare multiple of
	// 256 (up to 65280) derives the shift, the spelling the GNU assembler
	// canonicalises too.  .B takes no shift.
	ExtFormImmediate
	// ExtFormSignedImmediate is the signed immediate form of the SVE integer
	// multiply (immediate) class: MUL $-128, Z0.B computes Z0 = Z0 * -128.
	// Operands: simm8, Zdn.  No shift exists in this class.
	ExtFormSignedImmediate
	// The amd64 layer's operand shapes, sources first, destination last.
	// The vector register class an entry takes comes from the encoding
	// template (the L'L field names it), not from the form.
	// ExtFormAmdVec3 is the EVEX non-destructive three-vector form:
	// VCVTNE2PS2BF16 Z6, Z5, Z4.  Operands: src1, src2, dest.
	ExtFormAmdVec3
	// ExtFormAmdVec3Half is the EVEX non-destructive three-vector form whose
	// destination is the half-width companion of the two sources, equal at
	// 128 bits: VCVTBIASPH2BF8 X6, Z5, Z4, where L'L names the sources.
	// Operands: src1, src2, dest.
	ExtFormAmdVec3Half
	// ExtFormAmdVec2 is the two-vector form: VPOPCNTD Z1, Z2, VCOMISH X1, X2.
	// Operands: src, dest.
	ExtFormAmdVec2
	// ExtFormAmdVec2Half is the two-vector form whose destination is the
	// half-width companion of the source, equal at 128 bits: VCVTNEPS2BF16
	// Y6, Z5.  Operands: src, dest.
	ExtFormAmdVec2Half
	// ExtFormAmdVec2Wide is the two-vector form whose source is the half-width
	// companion of the destination, equal at 128 bits: VCVTPH2DQ Z6, Y5, where
	// L'L names the destination.  Operands: src, dest.
	ExtFormAmdVec2Wide
	// ExtFormAmdVec2Quarter is the two-vector form whose source is the
	// quarter-width companion of the destination, the XMM class at every
	// length: VCVTPH2QQ Z6, X5.  Operands: src, dest.
	ExtFormAmdVec2Quarter
	// ExtFormAmdVec2ToQuarter is the two-vector form whose destination is the
	// quarter-width companion of the source, the XMM class at every length:
	// VCVTQQ2PH X6, Z5.  Operands: src, dest.
	ExtFormAmdVec2ToQuarter
	// ExtFormAmdMask2 is the form with an opmask destination and two vector
	// sources: VP2INTERSECTD K0, Z2, Z1.  Operands: src1, src2, dest.
	ExtFormAmdMask2
	// ExtFormAmdVecGprVec is the three-operand conversion with a
	// general-register source: VCVTSI2SH X1, X2, EAX.  Operands: src1, gpr,
	// dest.
	ExtFormAmdVecGprVec
	// ExtFormAmdGprVec is the two-operand form with a general-register
	// source and a vector destination: VMOVW X1, EAX.  Operands: gpr, dest.
	ExtFormAmdGprVec
	// ExtFormAmdVecGpr is the two-operand form with a vector source and a
	// general-register destination: VMOVW EAX, X1 and VCVTSH2SI EAX, X1.
	// Operands: src, dest.
	ExtFormAmdVecGpr
	// ExtFormAmdVec3Imm is the three-vector form with a control immediate,
	// VGETMANTSH $11, X28, X29, X30 style: the immediate leads, the order
	// the reference listings write it in.  Operands: imm, src1, src2, dest.
	// The immediate's layout is named by the entry's Imm8 kind.
	ExtFormAmdVec3Imm
	// ExtFormAmdMask2Imm is the opmask-destination form with a control
	// immediate: VCMPSH $7, X28, X29, K5.  Operands: imm, src1, src2, dest,
	// where dest is an opmask register and the immediate's layout is named
	// by the entry's Imm8 kind.
	ExtFormAmdMask2Imm
	// ExtFormAmdVec2Imm is the two-vector form with a control immediate,
	// VRNDSCALEPH $0x7b, Z5, Z6 style: the immediate leads, the order the
	// reference listings write it in.  Operands: imm, src, dest, and the
	// immediate's layout is named by the entry's Imm8 kind.
	ExtFormAmdVec2Imm
	// ExtFormAmdMemVec is the memory-load form: VMOVSH X30, 4660(R8) shape,
	// the manual's xmm1, m16 lines that stand beside the register form.
	// Operands: mem, dest.
	ExtFormAmdMemVec
	// ExtFormAmdVecMem is the memory-store form: VMOVSH 4660(R9), X29
	// shape, the manual's m16, xmm1 lines.  Operands: src, mem.
	ExtFormAmdVecMem
	// ExtFormAmdNone is the amd64 zero-operand system form, SERIALIZE,
	// CLUI and their kin: the template's bytes are the whole word and its
	// ModR/M a fixed byte the mnemonic names.  Operands: none.
	ExtFormAmdNone
	// ExtFormAmdRm16 is the legacy r/m16 form, LKGS AX and LKGS 4660(RCX)
	// shape: one 16-bit register or m16 memory operand in the ModR/M r/m
	// field, the template's reg field fixed.  Operands: src.
	ExtFormAmdRm16
	// ExtFormAmdRm64 is the legacy form whose one 64-bit register rides the
	// ModR/M r/m field, SENDUIPI RCX shape: register alone, no memory form
	// and no other width, the split the GNU assembler draws on the family.
	// Operands: src.
	ExtFormAmdRm64
	// ExtFormAmdMem8 is the legacy m8 form, PREFETCHIT0 (RCX) shape: one
	// memory operand alone in the ModR/M r/m field, the register form the
	// same opcode's hint NOP spells and the entry refuses.  Operands: mem.
	ExtFormAmdMem8
	// ExtFormPredicateLogical is the predicate logical-operation form of the
	// SVE2.1 predicate classes: PAND P4.B, P2.B, P1.Z, P14.B computes
	// P14 = P4 AND P2 over the active lanes of P1.  Operands: Pm.B, Pn.B,
	// Pg/Z, Pd.B.  The zeroing qualifier on the governing predicate is part
	// of the spelling; every arrangement is .B and the class carries no size
	// field.
	ExtFormPredicateLogical
	// ExtFormPredicateSelect is PSEL's form, PSEL P4.B, P2.B, P1, P14.B:
	// the governing predicate arrives bare, without a qualifier.  Otherwise
	// identical to ExtFormPredicateLogical.
	ExtFormPredicateSelect
	// ExtFormPredicateLogicalDest is the break form whose first operand is
	// the destination read back: PBRKN P4.B, P2.B, P1.Z, P4.B.  Operands:
	// Pdm.B, Pn.B, Pg/Z, Pdm.B, with operand 1 required to equal operand 4;
	// the encoding carries the register once.
	ExtFormPredicateLogicalDest
	// ExtFormPredicateBreak is the three-operand break form, PBRKA P5.B,
	// P9.Z, P2.B.  Operands: Pn.B, Pg/Z or Pg/M (both spellings encode the
	// one word the manual gives), Pd.B.  The governing predicate is the wide
	// four-bit field, P0-P15.
	ExtFormPredicateBreak
	// ExtFormPredicateBreakZero is ExtFormPredicateBreak with the zeroing
	// qualifier alone, PBRKAS P5.B, P9.Z, P4.B.
	ExtFormPredicateBreakZero
	// ExtFormPredicatePermute is the predicate permutation form, PTRN1 P5.D,
	// P4.D, P2.D.  Operands: Pm.T, Pn.T, Pd.T under one shared arrangement
	// (.B, .H, .S or .D), which feeds the size field.
	ExtFormPredicatePermute
	// ExtFormPredicateFirst is PFIRST's form, PPFIRST P5.B, P9, P5.B, with
	// the destination read back like ExtFormPredicateLogicalDest.  Operands:
	// Pdn.B, Pg (bare), Pdn.B.
	ExtFormPredicateFirst
	// ExtFormPredicateNext is PNEXT's form, PPNEXT P5.D, P4, P5.D, the
	// destination-read-back shape with an arrangement and a size field.
	// Operands: Pdn.T, Pv (bare), Pdn.T.
	ExtFormPredicateNext
	// ExtFormPredicateOne writes or reads a single predicate, PPFALSE P13.B
	// or the unpredicated RDFFR P13.B.  Operands: Pd.B.
	ExtFormPredicateOne
	// ExtFormPredicateWrite is WRFFR's single-source form, PWRFFR P13.B: the
	// one predicate sits in the source slot, not the destination.
	// Operands: Pn.B.
	ExtFormPredicateWrite
	// ExtFormPredicateFFRRead is the predicated first-fault read, PRDFFR
	// P14.Z, P0.B.  Operands: Pg/Z, Pd.B; the governing predicate is the
	// wide four-bit field.
	ExtFormPredicateFFRRead
	// ExtFormPredicateMove is the predicate reverse, PREV P14.S, P13.S.
	// Operands: Pn.T, Pd.T under one shared arrangement.
	ExtFormPredicateMove
	// ExtFormPredicateUnpack is the predicate unpack, PPUNPKHI P14.B, P0.H:
	// the arrangements are fixed by the class (.B source, .H destination)
	// and carry no size field.  Operands: Pn.B, Pd.H.
	ExtFormPredicateUnpack
	// ExtFormPredicateTest is PTEST, PPTEST P14.B, P0, which sets the flags
	// and takes no destination.  Operands: Pn.B, Pg (bare).
	ExtFormPredicateTest
	// ExtFormWhile is the while-compare form, PWHILELT R2, R10, P10.H:
	// P10 counts the lanes where the signed comparison holds.  Operands:
	// Rm (R0-R30), Rn (R0-R30), Pd.T, the arrangement feeding the size
	// field.  The first written register is the comparison bound and the
	// second the start of the count, the order the toolchain's corpus
	// spells and the JIT run under qemu-user confirmed: PWHILELT R1, R0,
	// P0.S with R1=4 builds four active lanes.
	ExtFormWhile
	// ExtFormPredicateCounter is PTRUE's counter-register form, PPTRUE
	// PN14.S: the destination is a predicate-as-counter register, spelled
	// PN8-PN15 and encoded as reg-8 in the three-bit field.  Operands:
	// PNd.T.
	ExtFormPredicateCounter
	// ExtFormNone takes no operands at all, SETFFR.
	ExtFormNone
	// ExtFormZUnary is the SVE2.1 Z-alias unary predicated form, ZABS Z7.D,
	// P4.M, Z13.D.  Operands: Zn.T, Pg/M or Pg/Z (the row's PgQual says
	// which), Zd.T, one shared arrangement feeding the size field, or the
	// row's fixed arrangement where the class locks one (.Q, .D).  Fields:
	// Zn in the source slot, Pg narrow, Zd in the destination.
	ExtFormZUnary
	// ExtFormZPredicatedSource is the Z-alias binary predicated form,
	// ZADD Z15.B, Z0.B, P3.M, Z0.B: the destination's source copy is
	// spelled and must equal the destination.  Operands: Zm.T, Zdn.T,
	// Pg/M, Zdn.T.  Fields: Zm in the first-source slot at bits 9..5, Pg
	// narrow, Zdn in the destination slot; bits 16..20 are class bits no
	// operand touches.
	ExtFormZPredicatedSource
	// ExtFormZImmediateSource is the Z-alias immediate form, ZADD $6,
	// Z7.D, Z7.D: the destination's source copy is spelled and must equal
	// the destination, the register encoding carried once.  Operands:
	// imm{, LSL #8}, Zdn.T, Zdn.T.
	ExtFormZImmediateSource
	// ExtFormZSelect is the vector select, ZSEL Z23.B, Z21.B, P14, Z2.B.
	// Operands: Zm.T, Zn.T, Pv (bare), Zd.T, one shared arrangement.
	ExtFormZSelect
	// ExtFormZGov is the governed compact/expand, ZCOMPACT Z7.D, P4,
	// Z13.D.  Operands: Zn.T, Pg (bare), Zd.T, one shared arrangement.
	ExtFormZGov
	// ExtFormZMove is the vector reverse, ZREV Z1.S, Z26.S.  Operands:
	// Zn.T, Zd.T, one shared arrangement.
	ExtFormZMove
	// ExtFormZMoveBare is MOVPRFX's arrangement-less spelling, ZMOVPRFX
	// Z11, Z6.  Operands: Zn, Zd, no suffixes at all.
	ExtFormZMoveBare
	// ExtFormZUnpack is the vector unpack, ZSUNPKHI Z15.B, Z0.H: the
	// source is locked to .B, the destination's arrangement feeds the size
	// field.  Operands: Zn.B, Zd.T.
	ExtFormZUnpack
	// ExtFormZFromGeneral copies a general register into a vector,
	// ZDUP R2, Z10.D and ZINSR R2, Z10.D: the class locks the arrangement
	// into the word, so the row's Arr is validated and nothing is encoded
	// from it.  Operands: R (R0-R30), Zd.T.
	ExtFormZFromGeneral
	// ExtFormVectorsZm is the unpredicated three-vector form whose
	// spelled order starts with the second source: ZADD Z7.D, Z23.D, Z13.D
	// spells Zm first, where the SVE1-era spellings spell Zn first.  The
	// fields are the standard three-vector slots; only the operand order
	// differs.  Rows with a fixed arrangement (the .D logical aliases, the
	// .Q permutations) validate it and write no size field.
	ExtFormVectorsZm
	// ExtFormZLastReg is the last-active-element to register,
	// ZLASTA Z10.D, P3, R15.  Operands: Zn.T, Pg (bare), R (R0-R30), the
	// arrangement feeding the size field.
	ExtFormZLastReg
	// ExtFormZReadBack is the SVE2 crypto three-operand form whose written
	// order spells the destination twice: ZSM4E Z7.S, Z6.S, Z6.S.  Operands:
	// Zn.T, Zd.T, Zd.T, where operands 2 and 3 name the same register and
	// the encoding carries it once; the row's arrangement is locked into
	// the word.
	ExtFormZReadBack
	// ExtFormZSameReg is the SVE2 AES unary whose source is the destination
	// read back: ZAESIMC Z11.B, Z11.B.  Operands: Zd.T, Zd.T, the same
	// register twice, encoded once in the destination slot.
	ExtFormZSameReg
	// ExtFormCTerm is the SVE2 loop-condition terminator, CTERMEQ ZR, R25.
	// Operands: Rm (R0-R30 or ZR), Rn (R0-R30 or ZR), both in the standard
	// five-bit slots; the class sets no register result, only the flags.
	ExtFormCTerm
	// ExtFormCountP is the count-active-elements form, PCNTP P2.B, P14, R2.
	// Operands: Pn.T, Pg (bare), Rd (R0-R30 or ZR); the arrangement feeds
	// the size field, Pg occupies the wide four-bit field and Pn the
	// five-bit source slot.
	ExtFormCountP
	// ExtFormCountPn is the predicate-counter step whose count lands in a
	// general register, PDECP P14.S, ZR (the dropped spelling) or PDECP P0.B,
	// R0.  Operands: Pn.T, Rd; the predicate occupies the four-bit field at
	// bits 8..5, the register the destination slot, and the arrangement feeds
	// the size field.
	ExtFormCountPn
	// ExtFormCountPnW is the predicate-counter step with a scalar result,
	// PSQDECPW R8, P10.D, R8.  Operands: Rd, Pn.T, Rd, where operands 1 and
	// 3 name the same register; the predicate occupies the four-bit field at
	// bits 8..5 and its arrangement feeds the size field.
	ExtFormCountPnW
	// ExtFormReduce is the SVE reduction into a SIMD scalar, ZSADDVD Z6.B,
	// P3, V2.  Operands: Zn.T, Pg (bare), Vd (V0-V31); the governing
	// predicate is the narrow three-bit field and the row's arrangement is
	// either locked into the word or read off Zn where the class sizes from
	// the source.
	ExtFormReduce
	// ExtFormReduceReadBack is the strict-accumulation reduction whose SIMD
	// destination is spelled twice, ZFADDAD Z9.D, V10, P2, V10.  Operands:
	// Zn.T, Vd, Pg (bare), Vd, where operands 2 and 4 name the same
	// register.
	ExtFormReduceReadBack
	// ExtFormSveLoad is the gather load: ZLD1B (Z6.D)(R14), P4.Z, [Z13.D].
	// Operands: mem (the addressing mode the row's SveMode names), Pg/Z
	// (P0-P7, zeroing), Zt.T (the row's locked list arrangement).  The first
	// parenthesised register or the scaled immediate fills the second-source
	// slot, the second parenthesis or the immediate-mode base the first-
	// source slot, the predicate the narrow governing field and the list
	// register the destination slot.
	ExtFormSveLoad
	// ExtFormSveStore is the scatter store: ZST1B [Z7.D], P4, (R21)(R7).
	// Operands: Zt.T (the row's locked list arrangement), Pg (bare, P0-P7),
	// mem.  The field layout mirrors the load with the list first.
	ExtFormSveStore
	// ExtFormNarrow is the SVE2.1 two-to-one narrowing form, ZADDHNB Z22.S,
	// Z10.S, Z8.H: two wide vectors sum and the destination keeps the high
	// half of each result.  Operands: Zm.T2, Zn.T2, Zd.T, where T2 is one
	// step wider than T (.H+.B, .S+.H, .D+.S).  The single size field
	// over-determines the pair, so the arrangements are validated together.
	ExtFormNarrow
	// ExtFormQuadReduce is the SVE2.1 quadword reduction, the accumulator
	// first: ZADDQV Z25.S, P3, V5.S4.  Operands: Zdn.T, Pg (bare, P0-P7),
	// Vn with the counted quadword spelling .B16, .H8, .S4 or .D2 matching
	// Zdn's arrangement.  The fields place Zdn in the first-source slot,
	// the predicate in the narrow governing field and the vector in the
	// destination slot, the reduction class's own layout.
	ExtFormQuadReduce
	// ExtFormShiftWide is the wide-vector shift, ZASR Z7.D, Z6.H, Z13.H:
	// the shift amounts ride a double-width vector locked to .D while the
	// shifted data shares one narrower arrangement, which feeds the size
	// field.  Operands: Zm.D, Zn.T, Zd.T.
	ExtFormShiftWide
	// ExtFormConvert is the SVE2 BFloat16 convert with a governing
	// predicate, ZBFCVT Z13.S, P1.M, Z22.H: a narrowing convert from
	// single-precision to BFloat16 whose source is locked to .S and
	// destination to .H, rounded through FPConvertBF under FPCR.  The NT
	// rows land their results in the odd destination halfwords.  Operands:
	// Zn.S, Pg/M or Pg/Z (the row's PgQual names which), Zd.H.  Fields: Zn
	// in the first-source slot, Pg narrow, Zd in the destination slot.
	ExtFormConvert
	// ExtFormMulPred is the SVE2 BFloat16 multiply-accumulate with an
	// independent destination, ZBFMLA Z23.H, Z13.H, P1.M, Z22.H.  Operands:
	// Zm.H, Zn.H, Pg/M, Zda.H.  Fields: Zm at bits 16..20, Zn in the
	// first-source slot, Pg narrow, Zda in the destination slot.
	ExtFormMulPred
	// ExtFormVLArith is the vector-length arithmetic, ADDVL $9, R11, RSP:
	// a signed imm6 multiple of the vector length added to a general
	// register, either slot spelled RSP.  Operands: imm, Rn|SP, Rd|SP.
	// Fields: the imm6 at bits 10..5, Rn at bits 20..16, Rd at bits 4..0.
	ExtFormVLArith
	// ExtFormVLRead is the vector-length read, RDVL $1, R27.  Operands:
	// imm, Rd (R0-R30).  Fields: the imm6 at bits 10..5, Rd at bits 4..0.
	ExtFormVLRead
	// ExtFormCompare is the SVE compare to a predicate destination,
	// ZCMPEQ Z0.H, Z2.H, P0.Z, P14.H: the comparison writes the zeroing
	// predicate P0-P7 spelled with its zeroing qualifier.  Operands: Zm.T,
	// Zn.T, Pg/Z, Pd.T under one shared arrangement, which feeds the size
	// field.  Fields: Zm at bits 16..20, Zn in the first-source slot, Pg
	// narrow, Pd in the four-bit destination slot.
	ExtFormCompare
	// ExtFormCompareWide is the wide compare, ZCMPEQ Z0.D, Z12.S, P0.Z,
	// P14.S: the compared magnitudes ride a double-width vector locked to
	// .D while the compared data shares one narrower arrangement.  Operands:
	// Zm.D, Zn.T, Pg/Z, Pd.T.
	ExtFormCompareWide
	// ExtFormLongMul is the SVE2 BFloat16 lengthened multiply,
	// ZBFMLALB Z7.H, Z6.H, Z23.S: two halfword vectors multiply into a
	// word accumulator, the wide source locked to .S.  Operands: Za.H,
	// Zn.H, Zm.S (the row's Arr names the halfword pair).  Fields: Za at
	// bits 16..20, Zn in the first-source slot, Zm in the destination
	// slot.
	ExtFormLongMul
	// ExtFormThreeSource is the SVE2 three-source bitwise form, ZBCAX
	// Z23.D, Z13.D, Z21.D, Z21.D: two sources combine with the destination
	// under the class's own operation, locked to quadwords.  Operands:
	// Za.D, Zm.D, Zdn.D, Zdn.D, the last two naming the same register,
	// which the encoding carries once in the destination slot.
	ExtFormThreeSource
	// ExtFormCountPnVec is the predicate-counter step whose result stays a
	// vector, ZDECP P14.S, Z26.S: the vector is decremented in place by the
	// predicate's active element count.  Operands: Pm.T, Zdn.T; the
	// predicate occupies the four-bit field at bits 8..5, the vector the
	// destination slot, and the one arrangement both operands share feeds
	// the size field, which the class restricts to .H, .S and .D.
	ExtFormCountPnVec
	// ExtFormShiftImmPred is the predicated shift by immediate, ZSQSHL
	// $6, Z23.B, P1.M, Z23.B.  Operands: imm, Zdn.T, Pg/M, Zdn.T, the
	// destination spelled twice and encoded once.  The amount rides the
	// class's tsz:imm3 fields: C = esize + amount, split imm3 into bits
	// 7..5, the low tsz pair into bits 9..8 and the top tsz pair into
	// bits 23..22, where the tsz bits are the arrangement's own spelling
	// and double as its size encoding; no separate size field exists.
	// The amount runs 1..esize-1 and the merging qualifier is the only
	// one the class spells.
	ExtFormShiftImmPred
	// ExtFormShiftImmNarrow is the three-vector narrowing shift by
	// immediate, ZSHRNB $9, Z7.S, Z23.H: a right shift of the wide source
	// whose result the narrow destination keeps, one element step down
	// (.H+.B, .S+.H, .D+.S).  Operands: imm, Zn.Tb, Zd.T.  C = 2 x esize
	// - amount over the destination's element size, split imm3 into bits
	// 18..16, the low tsz pair into bits 20..19 and the top tsz bit into
	// bit 22; the amount runs 1..esize.
	ExtFormShiftImmNarrow
	// ExtFormShiftImmWide is the three-vector widening shift by
	// immediate, ZSSHLLB $5, Z22.S, Z10.D: a left shift of the narrow
	// source into a destination one element step up (.B+.H, .H+.S,
	// .S+.D).  Operands: imm, Zn.Tb, Zd.T.  C = esize + amount over the
	// source's element size, split like the narrowing class; the amount
	// runs 0..esize-1.
	ExtFormShiftImmWide
	// ExtFormShiftImmSame is the same-size shift by immediate, ZSRI $6,
	// Z7.D, Z23.D and its accumulating siblings ZSSRA, ZUSRA, ZSRSRA and
	// ZURSRA: a right shift within one shared arrangement, the
	// destination (or the read-modify-write accumulator) in the
	// destination slot.  Operands: imm, Zn.T, Zd.T.  C = 2 x esize -
	// amount over the shared element size, split imm3 into bits 18..16,
	// the low tsz pair into bits 20..19 and the top tsz pair into bits
	// 23..22; the amount runs 1..esize-1.
	ExtFormShiftImmSame
	// ExtFormShiftImmPredRight is the predicated right shift by
	// immediate, ZASR $6, Z23.B, P1.M, Z23.B and ZASRD beside it: the
	// right-shift counterpart of the predicated left shifts.  Operands:
	// imm, Zdn.T, Pg/M, Zdn.T.  C = 2 x esize - amount over the
	// destination's element size, split like the predicated left shifts;
	// the amount runs 1..esize-1.
	ExtFormShiftImmPredRight
	// ExtFormShiftImmXar is the three-source extract and narrow, ZXAR
	// $6, Z23.B, Z21.B, Z21.B: the destination is spelled twice and
	// encoded once.  Operands: imm, Zm.T, Zdn.T, Zdn.T.  C = 2 x esize -
	// amount over the shared element size, split like the same-size
	// class; the amount runs 1..esize-1.
	ExtFormShiftImmXar
	// ExtFormMulAcc is the SVE FP multiply-accumulate over a governing
	// predicate, ZFMAD Z0.H, Z2.H, P0.M, Z14.H and the destructive-writing
	// siblings of FMLA: three register inputs, of which the first spelled
	// rides the second-source slot at bits 20..16, the second the
	// first-source slot at bits 9..5, the predicate the narrow merging
	// field and the last the destination slot.  Operands: Za.T, Zn.T,
	// Pg/M, Zda.T under the row's locked arrangement, whose FP size bits
	// the ladder H=01, S=10, D=11 places at bits 23..22 bakes into the
	// word itself.
	ExtFormMulAcc
	// ExtFormShiftImmNarrowDual is the SVE2.1 dual-register narrowing
	// shift by immediate, ZSQRSHRN $6, [Z2.S-Z3.S], Z10.H: two
	// consecutive wide sources spell one bracketed dash list, of which
	// the encoding carries the first register alone, and the narrow
	// destination sits one element step below the list.  Operands: imm,
	// Zn1.Tb (the two-register list), Zd.T.  The amount rides the imm4
	// field at bits 19..16 as esize - amount over the destination's
	// element size, where esize is the destination's own, and runs
	// 1..esize.
	ExtFormShiftImmNarrowDual
	// ExtFormSveLoadMulti is the SME2 multi-vector gather load, ZLDNT1B
	// (R2)(R3), PN10.Z, [Z24.B-Z27.B]: a predicate-as-counter governs and
	// the range list names two or four consecutive registers.  Operands:
	// mem (the addressing mode the row's SveMode names), PN/Z (PN8-PN15),
	// the range list under the row's locked arrangement.  The Zt field
	// carries the first register divided by the list length.
	ExtFormSveLoadMulti
	// ExtFormSveStoreMulti is the SME2 multi-vector scatter store, ZSTNT1B
	// [Z4.B-Z7.B], PN12, (R12)(RSP): the range list leads, a bare
	// predicate-as-counter follows and the memory operand closes.
	// Operands: the range list, PN (bare, PN8-PN15), mem.
	ExtFormSveStoreMulti
	// ExtFormSvePrefetch is the SVE prefetch, PPRFB (R8)(RSP), P3,
	// PSTL3KEEP and ZPRFB (Z6.S.SXTW)(R14), P2, PLDL1STRM: no vector is
	// transferred, the operation rides the four-bit prfop field the
	// prefetch-operation names fill.  Operands: mem (the addressing mode
	// the row's SveMode names), Pg (bare, P0-P7), prfop (one of the
	// fourteen names, which the assembler resolves to its four-bit value).
	ExtFormSvePrefetch
	// ExtFormZCopyScalar is the SVE2.1 scalar copy into a vector's active
	// lanes, ZCPY R20, P1.M, Z2.D and its W-register and SIMD twins: the
	// scalar sits in the first-source slot, the governing predicate is the
	// narrow three-bit field with the merging qualifier.  Operands: scalar
	// (general, R31 as RSP, or SIMD), Pg/M, Zd.T, the arrangement feeding
	// the size field.
	ExtFormZCopyScalar
	// ExtFormZCopyImm is the SVE2.1 immediate copy into a vector's active
	// lanes, ZCPY $6, P5.M, Z6.H: a signed imm8 with the optional LSL #8
	// the shift bit carries, the governing predicate the wide four-bit
	// field whose qualifier the row names.  Operands: imm{, LSL #8},
	// Pg/M or Pg/Z, Zd.T.
	ExtFormZCopyImm
	// ExtFormZDupIndexed is the SVE2.1 indexed duplication, ZDUP Z27.Q[1],
	// Z25.Q and ZDUPQ Z8.H[2], Z15.H: one lane of the source vector splats
	// across the destination.  Operands: Zn.T[idx], Zd.T under one shared
	// arrangement; the index rides the bits the arrangement's size
	// specifier leaves free, and the row's template carries the size.
	ExtFormZDupIndexed
	// ExtFormZDupImm is the SVE2.1 immediate duplication, ZDUP $9, Z11.B:
	// a signed imm8 with the optional LSL #8, no governing predicate.
	// Operands: imm{, LSL #8}, Zd.T.
	ExtFormZDupImm
	// ExtFormZDupMask is the SVE2.1 logical-mask duplication, ZDUPM $7,
	// Z6.H: the constant is the AArch64 logical immediate over the
	// arrangement's element, the thirteen N:immr:imms bits at 18..5.
	// Operands: const, Zd.T.
	ExtFormZDupMask
	// ExtFormZExt is the SVE2.1 byte extract, ZEXT $6, Z23.B, Z13.B, Z13.B
	// and its quadword twin ZEXTQ: the read-back destination is spelled
	// twice and encoded once.  Operands: imm, Zm.B, Zdn.B, Zdn.B; the
	// amount splits into the five-bit imm8h at 24..20 and the three-bit
	// imm8l at 12..10 (the quadword form carries its three bits at 18..16).
	ExtFormZExt
	// ExtFormZExtList is the SME2 byte extract over a two-register list,
	// ZEXT $6, [Z7.B, Z8.B], Z6.B: the consecutive pair supplies the 256
	// bits the extraction window slides over.  Operands: imm (0..7), the
	// list, Zd.B.
	ExtFormZExtList
	// ExtFormPExt is the SVE2.1 predicate extract, PPEXT PN11[1], P13.S:
	// one half of the predicate-as-counter register widens into the
	// destination predicate.  Operands: PNn[imm] (PN8-PN15, index 0..3),
	// Pd.T, the arrangement feeding the size field.
	ExtFormPExt
	// ExtFormPExtList is the two-destination predicate extract, PPEXT
	// PN11[1], [P13.S, P14.S]: the halves land in two consecutive
	// predicates.  Operands: PNn[imm], the list.
	ExtFormPExtList
	// ExtFormFPConvert is the SVE floating-point precision conversion,
	// ZFCVT Z13.H, P1.M, Z22.S: the source and the destination carry
	// different element sizes, so every row names both arrangements, SrcArr
	// for the first operand's and Arr for the destination's, and the size
	// pair bakes into the row's own word.  Operands: Zn.Tb, Pg/M or Pg/Z
	// (the row's PgQual names which, the narrow P0-P7 field), Zd.T.
	ExtFormFPConvert
	// ExtFormZConvList is the SVE2.1 precision conversion from a
	// two-register list, ZFCVTN [Z2.H-Z3.H], Z10.B: the consecutive pair
	// spells the wide sources and the narrow destination sits one element
	// step below, both arrangements named by the row (SrcArr the list's,
	// Arr the destination's) and baked into its word.  Operands: Zn1.Tb
	// (the two-register list), Zd.T.
	ExtFormZConvList
	// ExtFormZConvert is the unpredicated width-pair precision convert,
	// ZSCVTFLT Z0.H, Z2.B: one source register, the destination one
	// element step above it, both arrangements named by the row (SrcArr
	// the source's, Arr the destination's) and baked into its word; no
	// governing predicate rides the encoding.  Operands: Zn.Tb, Zd.T.
	ExtFormZConvert
	// ExtFormFPImmPred is the SVE floating-point arithmetic against one of
	// the class's two constants, ZFADD $(1.0), Z5.D, P5.M, Z5.D: the
	// destination's source copy is spelled and must equal the destination,
	// the selector bit at bit 5 picks the constant, and which two constants
	// the class takes is the mnemonic's own (the fpImmPair table).  The
	// element size feeds bits 23..22.  Operands: const, Zdn.T, Pg/M, Zdn.T.
	ExtFormFPImmPred
	// ExtFormFPImmCompare is the SVE floating-point compare against zero,
	// ZFCMEQ $(0.0), Z7.D, P4.Z, P2.D: the constant is plus or minus zero,
	// the zeroing predicate P0-P7 spelled with its qualifier.  Operands:
	// #0.0, Zn.T, Pg/Z, Pd.T under one shared arrangement, which feeds
	// bits 23..22.
	ExtFormFPImmCompare
	// ExtFormFPImmCopy is the SVE2.1 floating-point copy into the active
	// lanes, ZFCPY $(2.0), P6.M, Z23.H: the constant is one of the FMOV
	// immediate set, the imm8 field at bits 12..5, the governing predicate
	// the wide four-bit field with the merging qualifier.  Operands:
	// const, Pg/M, Zd.T, the arrangement feeding bits 23..22.
	ExtFormFPImmCopy
	// ExtFormFPImmDup is the SVE2.1 floating-point duplication, ZFDUP
	// $(2.0), Z4.S: the constant is one of the FMOV immediate set, the imm8
	// field at bits 12..5, no governing predicate.  Operands: const, Zd.T,
	// the arrangement feeding bits 23..22.
	ExtFormFPImmDup
	// ExtFormFPComplexAdd is the SVE complex add against a rotated source,
	// ZFCADD $90, Z13.S, Z4.S, P4.M, Z4.S: the rotation is 90 or 270
	// degrees, one bit at bit 16; the destination's source copy is spelled
	// and must equal the destination.  Operands: rot, Zm.T, Zdn.T, Pg/M,
	// Zdn.T, the arrangement feeding bits 23..22.
	ExtFormFPComplexAdd
	// ExtFormFPComplexMul is the SVE complex multiply-accumulate over a
	// governing predicate, ZFCMLA $180, Z30.D, Z29.D, P7.M, Z25.D: the
	// rotation is 0, 90, 180 or 270 degrees, two bits at 14..13.
	// Operands: rot, Zm.T, Zn.T, Pg/M, Zda.T, the arrangement feeding
	// bits 23..22.
	ExtFormFPComplexMul
	// ExtFormFPComplexMulIdx is the SVE complex multiply-accumulate by an
	// indexed element, ZFCMLA $270, Z3.S[0], Z2.S, Z23.S: the rotation is
	// 0, 90, 180 or 270 degrees, two bits at 11..10, and the indexed Zm
	// field narrows with the arrangement (.H takes Zm0-Zm7 and a two-bit
	// index, .S Zm0-Zm15 and a one-bit one), both locked into the row's
	// word.  Operands: rot, Zm.T[idx], Zn.T, Zda.T.
	ExtFormFPComplexMulIdx
	// ExtFormFPTmad is the SVE2 triangular multiply-add against a rotated
	// source, ZFTMAD $3, Z13.S, Z9.S, Z9.S: the rotation index runs 0..7
	// in the imm3 field at bits 18..16, and the destination's source copy
	// is spelled and must equal the destination.  Operands: imm, Zm.T,
	// Zdn.T, Zdn.T, the arrangement feeding bits 23..22.
	ExtFormFPTmad
	// ExtFormZMad is the SVE2.1 integer multiply-accumulate, ZMAD Z0.H,
	// Z2.H, P0.M, Z14.H: the destination accumulator is spelled last, the
	// two sources in the first-source and second-source slots in the order
	// written.  Operands: Zn.T, Zm.T, Pg/M, Zda.T under one shared
	// arrangement.
	ExtFormZMad
	// ExtFormZLogicalSource is the SVE2.1 bitwise immediate form, ZAND $6,
	// Z7.D, Z7.D: the constant is the AArch64 logical immediate over the
	// element, the thirteen N:immr:imms bits at 17..5, and the destination
	// copy is spelled and encoded once.  The element size rides the
	// immediate itself, so the class bits above the field are fixed.
	ExtFormZLogicalSource
	// ExtFormWidenMul is the SVE2 widening multiply and dot wall, ZSMULLB
	// Z8.B, Z4.B, Z30.H and ZSDOT Z15.B, Z0.B, Z12.S: two narrow sources
	// under one arrangement combine into a destination the row's own width
	// pair names, one or two steps above.  The size bits the corpus rows
	// carry do not follow the arrangement ladder (the dot classes bake
	// per-width opcodes there), so each row locks both arrangements and
	// bakes its size bits into the word.  Operands: Zm.Tb, Zn.Tb, Zd.T.
	ExtFormWidenMul
	// ExtFormExtractNarrow is the SVE2.1 saturating narrowing extract,
	// ZSQXTNB Z30.D, Z29.S: the wide source narrows into a destination one
	// element step below, both arrangements locked per row with the size
	// bits baked.  Operands: Zn.Tb, Zd.T.
	ExtFormExtractNarrow
	// ExtFormAccLong is the SVE2 pairwise accumulating lengthen, ZUADALP
	// Z14.S, P1.M, Z1.D: neighbouring wide source elements sum into a
	// destination one element step below under a governing predicate.  The
	// row locks both arrangements and the size bits ride the word.
	// Operands: Zn.Tb, Pg/M, Zd.T.
	ExtFormAccLong
	// ExtFormAddWide is the SVE2 add-wide class, ZSADDWB Z22.S, Z10.D,
	// Z5.D: a narrow first source widens into the wide second source's
	// element under one shared wide arrangement, the destination as wide.
	// Operands: Zm.Tb, Zn.T, Zd.T; the size field follows the wide pair.
	ExtFormAddWide
	// ExtFormIndexed is the same-width indexed multiply, ZMLA Z6.H[3],
	// Z23.H, Z13.H and the indexed dots: one lane of the first source
	// multiplies into the accumulator, the index riding bits 20..19 with
	// the register below them (Z0-Z7).  Operands: Zm.T[i], Zn.T, Zda.T,
	// both arrangements locked per row with the size bits baked.
	ExtFormIndexed
	// ExtFormIndexedRot is the rotated indexed complex multiply, ZCMLA -e,
	// Z5.H[3], Z16.H, Z26.H: the rotation constant leads, one lane of the
	// second source multiplies into the accumulator.  Operands: the
	// rotation immediate, Zm.T[i], Zn.T, Zda.T.
	ExtFormIndexedRot
	// ExtFormRotateVec is the rotated complex multiply by a whole vector,
	// ZCMLA $180, Z19.S, Z20.S, Z9.S: the rotation constant leads.  Operands:
	// the rotation immediate, Zm.T, Zn.T, Zda.T.
	ExtFormRotateVec
	// ExtFormCAdd is the rotated complex add, ZCADD $270, Z25.S, Z22.S,
	// Z22.S: the destination is spelled twice and encoded once.  Operands:
	// the rotation immediate, Zn.T, Zd.T, Zd.T.
	ExtFormCAdd
	// ExtFormCompareImm is the SVE2.1 compare against an immediate: imm,
	// Zn.T, Pg/Z, Pd.T, the signed imm5 riding the second-source slot; the
	// reversed comparisons (HS, HI) encode the element-size complement of
	// the constant.
	ExtFormCompareImm
	// ExtFormLastScalarV is the last-active-element read into a SIMD
	// register, ZLASTAB Z6.B, P3, V2 and its H, S and D twins: the B, H,
	// S or D suffix names the width, the arrangement locked with the size
	// bits baked.  Operands: Zn.T, Pg, Vd.
	ExtFormLastScalarV
	// ExtFormLastScalarR is the last-active-element read into a general
	// register, ZLASTAW Z6.B, P3, R2: the W suffix spells the .B read.
	// Operands: Zn.B, Pg, Rd.
	ExtFormLastScalarR
	// ExtFormCLastScalarR is the conditional last-active-element extract
	// into a general register, ZCLASTA Z9.D, R10, P2, R10 and its W
	// spelling: the read-modify-write scalar spelled twice and encoded
	// once, the governing predicate bare.  The Xd row bakes the size bits
	// to .D, over which the arrangement's own size ors without changing
	// the word; the W row leaves the bits to the arrangement.  Operands:
	// Zm.T, Rdn, Pg, Rdn.
	ExtFormCLastScalarR
	// ExtFormCLastScalarV is the conditional last-active-element extract
	// into a SIMD register, ZCLASTAB Z2.B, V29, P1, V29 and its H, S and D
	// twins: the suffix names the width, the arrangement locked with the
	// size bits baked, the scalar spelled twice and encoded once.
	// Operands: Zm.T, Vdn, Pg, Vdn.
	ExtFormCLastScalarV
	// ExtFormInsertScalarV is the scalar insertion from a SIMD register,
	// ZINSRB V25, Z11.B and its H, S and D twins: the suffix names the
	// width.  Operands: Vn, Zd.T.
	ExtFormInsertScalarV
	// ExtFormInsertScalarR is the scalar insertion from a general register,
	// ZINSRW R25, Z11.B: the W suffix spells the .B insertion.  Operands:
	// Rn, Zd.B.
	ExtFormInsertScalarR
	// ExtFormIndexVec is the element-index construction, ZINDEX R13, R20,
	// Z9.D: two sources, each a general register or a five-bit immediate,
	// a start and a step the destination fills from.  Operands: Rm or imm,
	// Rn or imm, Zd.T.
	ExtFormIndexVec
	// ExtFormWhileList is the two-destination while comparison, PWHILEGE
	// R2, R10, [P10.H, P11.H]: the loop-terminating condition writes a
	// consecutive predicate pair, of which the encoding carries the first
	// and a marker bit.  Operands: Rm, Rn, the predicate list.
	ExtFormWhileList
	// ExtFormWhileVL is the vector-length-multiplied while comparison of
	// SVE2.2, PWHILEGE VLx4, R21, R9, PN12.H: the multiplier scales both
	// comparands and the loop counter lands in a predicate-as-counter.
	// Operands: VLx4, Rm, Rn, PN.T.
	ExtFormWhileVL
	// ExtFormPMov is the whole-predicate move of SVE2.2, ZPMOV Z11, P0.B
	// and its reverse: a vector's low bits and a predicate exchange their
	// contents, the row naming the direction.  Operands: Zn, Pn.T, or the
	// reverse.
	ExtFormPMov
	// ExtFormShiftImmLeft is the unpredicated left shift by immediate,
	// ZLSL $6, Z7.D, Z23.D and ZSLI $6, Z7.D, Z23.D: a three-vector shape
	// with no governing predicate, the amount riding the class's tsz:imm3
	// fields as C = esize + amount, the same split the same-size class
	// carries.  Operands: imm, Zn.T, Zd.T.
	ExtFormShiftImmLeft
	// ExtFormPMovIndexed is the indexed predicate move of SVE2.2, ZPMOV
	// Z27[1], P13.S and its reverse: one byte, halfword, word or doubleword
	// slice of the vector, named by the index, exchanges 128 bits of the
	// predicate.  Operands: Zn[imm], Pn.T, or the reverse; the row locks the
	// arrangement and the index layout (.H one bit at 17, .S two bits at
	// 18..17, .D three bits split 22 and 18..17).
	ExtFormPMovIndexed
	// ExtFormZAdr is the SVE2.2 vector-plus-vector address, ZADR (Z16.S)(Z12.S),
	// Z13.S: the base and the offset are both scalable vectors, the extension
	// or element size riding bits 23..22 the row's own word names and the
	// optional shift amount the imm3 field at bits 12..10.  Operands: mem
	// (vector base, vector offset), Zd.T.
	ExtFormZAdr
	// ExtFormZLuti is the SVE2.2 table lookup, ZLUTI2 Z6[3], [Z23.B], Z13.B:
	// the indexed source picks the bytes each element reads out of the table.
	// Operands: Zm[imm] (bare of arrangement), the table list (one register,
	// or two consecutive on the ZLUTI4 halfword pair row and the SVE2.3
	// ZLUTI6 row), Zd.T.
	ExtFormZLuti
	// ExtFormZTbl is the SVE2.2 table extract, ZTBL Z7.D, [Z23.D], Z13.D and
	// its quadword twin ZTBLQ: each element of the first source indexes four
	// bytes of the table.  Operands: Zm.T, the table list (one register, or
	// two consecutive on the pair row), Zd.T, the arrangement feeding bits
	// 23..22.
	ExtFormZTbl
	// ExtFormZSpliceRead is the SVE2.2 splice with the destination read back,
	// ZSPLICE Z15.B, Z0.B, P3, Z0.B: the active elements of the second source
	// replace the destination's, operands 2 and 4 naming the same register.
	// Operands: Zm.T, Zdn.T, Pv (bare), Zdn.T.
	ExtFormZSpliceRead
	// ExtFormZSpliceList is the SVE2.2 splice over a register pair, ZSPLICE
	// [Z7.D, Z8.D], P4, Z13.D: the two consecutive sources supply the elements
	// both halves of the vector take.  Operands: the two-register list, Pv
	// (bare), Zd.T, the arrangement feeding bits 23..22.
	ExtFormZSpliceList
	// ExtFormZAesMulti is the SVE2.2 multi-vector AES round, ZAESD Z21.Q[1],
	// [Z22.B-Z23.B], [Z22.B-Z23.B]: the indexed quadword key drives the round
	// over a two- or four-register group spelled twice and encoded once.
	// Operands: Zm.Q[imm] (index 0..3), the range list, the same list again.
	ExtFormZAesMulti
	// ExtFormCountPnVL is the SVE2.2 vector-length-multiplied predicate
	// count, PCNTP VLx2, PN13.D, R5: the counter predicate's active elements
	// sum into the register.  Operands: VLx2, PNn.T (PN0-PN15, a counter read
	// takes the whole bank), Rd, the arrangement feeding bits 23..22.
	ExtFormCountPnVL
	// ExtFormPredSpillLoad is the SVE2.2 predicate spill read, PLDR
	// (-VL*2)(RSP), P5: a scalar base with a VL-scaled signed nine-bit
	// multiplier, split low three bits at 12..10 and high six at 21..16.
	// Operands: mem, Pt (P0-P15).
	ExtFormPredSpillLoad
	// ExtFormPredSpillStore is the SVE2.2 predicate spill write, PSTR P14,
	// (-VL*1)(R0): the mirror of the load, the predicate leading.  Operands:
	// Pt (P0-P15), mem.
	ExtFormPredSpillStore
	// ExtFormVecSpillLoad is the SVE whole-vector register read, ZLDR
	// (-VL*2)(RSP), Z7: the same VL-scaled nine-bit scalar base the
	// predicate spill reads, the bare vector in the destination slot.
	// Operands: mem, Zt.
	ExtFormVecSpillLoad
	// ExtFormVecSpillStore is the SVE whole-vector register write, ZSTR Z11,
	// (-VL*1)(R0): the mirror of the load, the vector leading.  Operands:
	// Zt, mem.
	ExtFormVecSpillStore
	// ExtFormZPairMul is the SVE2.1 polynomial multiply over a register
	// pair, ZPMULL Z13.D, Z21.D, [Z22.Q-Z23.Q]: two .D sources and a
	// two-register .Q destination list whose start must be even.  Operands:
	// Zm.D, Zn.D, the pair list.
	ExtFormZPairMul
	// ExtFormAmdMask1Imm is the amd64 opmask-destination form with a control
	// immediate and a single vector source: VFPCLASSPH $123, Z2, K3.
	// Operands: imm, src, dest, where dest is an opmask register and the
	// immediate's layout is named by the entry's Imm8 kind.
	ExtFormAmdMask1Imm
	// ExtFormAmdGprMem is the amd64 general-register store into memory over
	// a legacy-prefixed 0F38 word: MOVDIRI AX, (BX) shape, the direct store,
	// and AADD CX, (DX) shape, the ordered read-modify-write.  Operands:
	// gpr, mem, the memory destination mandatory.
	ExtFormAmdGprMem
	// ExtFormAmdMemGpr is the amd64 memory read into a general register over
	// a legacy-prefixed 0F38 word: ENQCMD (DI), AX and MOVDIR64B (DI), AX
	// shape, the register the address holder the manual spells beside its
	// m512 source.  Operands: mem, gpr.
	ExtFormAmdMemGpr
	// ExtFormAmdGpr2Mem is the compare-and-add form of the CMPccXADD family,
	// a VEX word whose memory destination is mandatory: the addend rides
	// VEX.vvvv, the compare value the ModR/M reg field and the destination
	// the r/m field.  CMPOXADD CX, DX, (BX) shape.  Operands: addend, cmp,
	// mem.
	ExtFormAmdGpr2Mem
	// ExtFormAmdEvexGprMem is the amd64 general-register store into memory
	// over an EVEX word, the APX spelling of a legacy store family: the
	// register reaches 16 through 31 on the R bar prime, and the memory
	// base and index reach them too, the base naming its fourth bit raw
	// in byte one and the index inverted in byte two.  WRSSD R16D, (BX)
	// shape, the memory destination mandatory and the displacement
	// classic, the one scaling the word withholds.  Operands: gpr, mem.
	ExtFormAmdEvexGprMem
	// ExtFormAmdApxSrcRm is the APX flag-suppressed two-operand arithmetic
	// whose source rides the ModR/M reg field and whose destination rides
	// the r/m field, register or memory, the EVEX map 4 spelling of the
	// legacy ALU direction that reads the source in the reg field.
	// ADDL.NF AX, BX shape.  Operands: src gpr, dest r/m.
	ExtFormAmdApxSrcRm
	// ExtFormAmdApxRmDest is the APX two-operand form whose source rides
	// the r/m field, register or memory, and whose destination rides the
	// ModR/M reg field: the EVEX map 4 spelling of the legacy direction
	// that reads the destination in the reg field, the 03 arithmetic with
	// a memory source and the LZCNT class spelled on it.
	// LZCNTQ.NF AX, BX shape.  Operands: src r/m, dest gpr.
	ExtFormAmdApxRmDest
	// ExtFormAmdApxImmRm is the APX flag-suppressed immediate arithmetic
	// over the ModR/M slash the row names: the 83 word takes the imm8 the
	// value fits in, the 81 word the full imm32, and the destination rides
	// the r/m field, register or memory.  ADDL.NF $7, BX shape.
	// Operands: imm, dest r/m.
	ExtFormAmdApxImmRm
	// ExtFormAmdApxRm is the APX one-operand form whose operand rides the
	// r/m field, register or memory, under the ModR/M slash the row names:
	// the INC and DEC class, INCQ.NF AX shape.  Operands: r/m.
	ExtFormAmdApxRm
	// ExtFormAmdApxVvvvDest is the APX three-operand form with the new
	// data destination: the first source rides the ModR/M reg field, the
	// second the r/m field, register or memory, and the destination
	// reaches EVEX.vvvv with EVEX.ND set, the in-place r/m read replaced.
	// ADDL.NF CX, (BX), AX shape.  Operands: src gpr, src r/m, dest gpr.
	ExtFormAmdApxVvvvDest
	// ExtFormAmdApxNddSrcRm is the plain new-data-destination form of the
	// direction whose first source rides the ModR/M reg field: EVEX.ND
	// set, EVEX.NF clear, no .NF spelling on any operand.
	// SUBL CX, (BX), AX shape.  Operands: src gpr, src r/m, dest gpr.
	ExtFormAmdApxNddSrcRm
	// ExtFormAmdApxNddRmSrc is the plain new-data-destination form whose
	// first source rides the r/m field and whose second the ModR/M reg
	// field: the 03 and 2B arithmetic, the 0F AF multiply and the
	// 0F 44 conditional move read on it, the destination reaching
	// EVEX.vvvv.  IMULL (BX), AX, CX and CMOVQEQ AX, BX, CX shape.
	// Operands: src r/m, src gpr, dest gpr.
	ExtFormAmdApxNddRmSrc
	// ExtFormAmdApxNddImmRm is the plain new-data-destination immediate
	// arithmetic: the immediate first, the r/m operand under the slash
	// the template's ModR/M names, the destination in EVEX.vvvv, the 83
	// and 81 words split at the fold the assembler reads.
	// ADDL $7, (BX), AX shape.  Operands: imm, r/m, dest gpr.
	ExtFormAmdApxNddImmRm
	// ExtFormAmdApxNddRm is the plain new-data-destination one-source
	// form: the operand rides the r/m field under the slash the template
	// names and the destination reaches EVEX.vvvv, the INC and NEG class
	// promoted by the new destination.  INCQ AX, BX shape.
	// Operands: src r/m, dest gpr.
	ExtFormAmdApxNddRm
	// ExtFormAmdApxNddCount is the plain new-data-destination rotate with
	// the count staying in CL: the first operand names the count and
	// reaches no field of its own, the source rides the r/m field and
	// the destination EVEX.vvvv under the slash the template names.
	// RORL CX, DX, BX shape.  Operands: count gpr, src r/m, dest gpr.
	ExtFormAmdApxNddCount
)

// AmdApx reports whether the form is one of the APX scalar integer shapes:
// the flag-suppressed words, which demand the NoFlags decoration on their
// destination, and the plain new-data-destination words, which demand its
// absence.  The stray-decoration guard reads it off the row: a word of any
// other form has no place for the EVEX.NF bit, and an operand carrying the
// decoration is a refusal there, never a silently dropped one; on the plain
// forms the decoration is the row's own refusal, the NF bit left clear.
func (f ExtForm) AmdApx() bool {
	switch f {
	case ExtFormAmdApxSrcRm, ExtFormAmdApxRmDest, ExtFormAmdApxImmRm,
		ExtFormAmdApxRm, ExtFormAmdApxVvvvDest,
		ExtFormAmdApxNddSrcRm, ExtFormAmdApxNddRmSrc, ExtFormAmdApxNddImmRm,
		ExtFormAmdApxNddRm, ExtFormAmdApxNddCount:
		return true
	}
	return false
}

// Arity returns the operand count the form takes.
func (f ExtForm) Arity() int {
	switch f {
	case ExtFormVectors, ExtFormPredicated, ExtFormPredicatePermute,
		ExtFormPredicateFirst, ExtFormPredicateNext, ExtFormWhile,
		ExtFormPredicateBreak, ExtFormPredicateBreakZero,
		ExtFormZUnary, ExtFormZGov, ExtFormVectorsZm, ExtFormZImmediateSource:
		return 3
	case ExtFormPredicateLogical, ExtFormPredicateSelect, ExtFormPredicateLogicalDest,
		ExtFormZPredicatedSource, ExtFormZSelect, ExtFormThreeSource, ExtFormMulPred,
		ExtFormCompare, ExtFormCompareWide:
		return 4
	case ExtFormImmediate, ExtFormSignedImmediate, ExtFormPredicateFFRRead,
		ExtFormPredicateMove, ExtFormPredicateUnpack, ExtFormPredicateTest,
		ExtFormZMoveBare, ExtFormZFromGeneral,
		ExtFormZMove, ExtFormZUnpack:
		return 2
	case ExtFormAmdVec3, ExtFormAmdVec3Half, ExtFormAmdMask2, ExtFormAmdVecGprVec:
		return 3
	case ExtFormAmdVec2, ExtFormAmdVec2Half, ExtFormAmdVec2Wide, ExtFormAmdVec2Quarter,
		ExtFormAmdVec2ToQuarter, ExtFormAmdGprVec, ExtFormAmdVecGpr:
		return 2
	case ExtFormAmdVec3Imm, ExtFormAmdMask2Imm:
		return 4
	case ExtFormAmdVec2Imm, ExtFormAmdMask1Imm:
		return 3
	case ExtFormAmdMemVec, ExtFormAmdVecMem:
		return 2
	case ExtFormAmdGprMem, ExtFormAmdMemGpr, ExtFormAmdEvexGprMem,
		ExtFormAmdApxSrcRm, ExtFormAmdApxRmDest, ExtFormAmdApxImmRm,
		ExtFormAmdApxNddRm:
		return 2
	case ExtFormAmdApxRm:
		return 1
	case ExtFormAmdGpr2Mem, ExtFormAmdApxVvvvDest,
		ExtFormAmdApxNddSrcRm, ExtFormAmdApxNddRmSrc,
		ExtFormAmdApxNddImmRm, ExtFormAmdApxNddCount:
		return 3
	case ExtFormAmdNone:
		return 0
	case ExtFormAmdRm16, ExtFormAmdRm64:
		return 1
	case ExtFormAmdMem8:
		return 1
	case ExtFormPredicateOne, ExtFormPredicateWrite, ExtFormPredicateCounter:
		return 1
	case ExtFormZReadBack, ExtFormCountP, ExtFormCountPnW, ExtFormReduce, ExtFormZLastReg:
		return 3
	case ExtFormZSameReg, ExtFormCountPn, ExtFormCTerm, ExtFormVLRead:
		return 2
	case ExtFormCountPnVec:
		return 2
	case ExtFormShiftImmPred, ExtFormShiftImmPredRight, ExtFormShiftImmXar:
		return 4
	case ExtFormShiftImmNarrow, ExtFormShiftImmWide, ExtFormShiftImmSame:
		return 3
	case ExtFormShiftImmLeft:
		return 3
	case ExtFormMulAcc:
		return 4
	case ExtFormShiftImmNarrowDual:
		return 3
	case ExtFormReduceReadBack:
		return 4
	case ExtFormSveLoad, ExtFormSveStore, ExtFormNarrow, ExtFormQuadReduce, ExtFormShiftWide,
		ExtFormConvert, ExtFormLongMul:
		return 3
	case ExtFormVLArith:
		return 3
	case ExtFormSveLoadMulti, ExtFormSveStoreMulti, ExtFormSvePrefetch, ExtFormZCopyScalar,
		ExtFormZCopyImm, ExtFormZExtList:
		return 3
	case ExtFormZDupIndexed, ExtFormZDupImm, ExtFormZDupMask, ExtFormPExt, ExtFormPExtList,
		ExtFormZConvList, ExtFormZConvert, ExtFormFPImmDup:
		return 2
	case ExtFormZLogicalSource:
		return 3
	case ExtFormZMad:
		return 4
	case ExtFormWidenMul:
		return 3
	case ExtFormExtractNarrow:
		return 2
	case ExtFormAccLong:
		return 3
	case ExtFormAddWide:
		return 3
	case ExtFormIndexed:
		return 3
	case ExtFormIndexedRot, ExtFormRotateVec, ExtFormCAdd:
		return 4
	case ExtFormCompareImm:
		return 4
	case ExtFormLastScalarV, ExtFormLastScalarR, ExtFormIndexVec:
		return 3
	case ExtFormCLastScalarR, ExtFormCLastScalarV:
		return 4
	case ExtFormInsertScalarV, ExtFormInsertScalarR:
		return 2
	case ExtFormWhileList:
		return 3
	case ExtFormWhileVL:
		return 4
	case ExtFormPMov:
		return 2
	case ExtFormPMovIndexed:
		return 2
	case ExtFormZAdr:
		return 2
	case ExtFormZLuti, ExtFormZTbl, ExtFormZSpliceList:
		return 3
	case ExtFormZSpliceRead:
		return 4
	case ExtFormZAesMulti:
		return 3
	case ExtFormCountPnVL:
		return 3
	case ExtFormPredSpillLoad, ExtFormPredSpillStore:
		return 2
	case ExtFormVecSpillLoad, ExtFormVecSpillStore:
		return 2
	case ExtFormZPairMul:
		return 3
	case ExtFormZExt:
		return 4
	case ExtFormFPConvert, ExtFormFPImmCopy:
		return 3
	case ExtFormFPImmPred, ExtFormFPImmCompare, ExtFormFPComplexMulIdx, ExtFormFPTmad:
		return 4
	case ExtFormFPComplexAdd, ExtFormFPComplexMul:
		return 5
	case ExtFormNone:
		return 0
	default:
		return 0
	}
}

// Kinds returns the operand kind each position of the form wants, in the
// order the operands arrive.  The registry uses the list to pick the most
// specific rejection when every matching form refuses an operand list.
func (f ExtForm) Kinds() []ExtOperandKind {
	switch f {
	case ExtFormVectors:
		return []ExtOperandKind{ExtZReg, ExtZReg, ExtZReg}
	case ExtFormPredicated:
		return []ExtOperandKind{ExtZReg, ExtPReg, ExtZReg}
	case ExtFormImmediate, ExtFormSignedImmediate:
		return []ExtOperandKind{ExtImm, ExtZReg}
	// The amd64 forms return no kinds: the exact vector class depends on the
	// entry's encoding template (its L'L field), which the form alone cannot
	// name, and the encode paths diagnose the class themselves.
	case ExtFormPredicateLogical, ExtFormPredicateSelect, ExtFormPredicateLogicalDest:
		return []ExtOperandKind{ExtPReg, ExtPReg, ExtPReg, ExtPReg}
	case ExtFormPredicateBreak, ExtFormPredicateBreakZero:
		return []ExtOperandKind{ExtPReg, ExtPReg, ExtPReg}
	case ExtFormPredicatePermute:
		return []ExtOperandKind{ExtPReg, ExtPReg, ExtPReg}
	case ExtFormPredicateFirst, ExtFormPredicateNext:
		return []ExtOperandKind{ExtPReg, ExtPReg, ExtPReg}
	case ExtFormPredicateOne, ExtFormPredicateWrite, ExtFormPredicateCounter:
		return []ExtOperandKind{ExtPReg}
	case ExtFormPredicateFFRRead, ExtFormPredicateMove, ExtFormPredicateUnpack, ExtFormPredicateTest:
		return []ExtOperandKind{ExtPReg, ExtPReg}
	case ExtFormWhile:
		return []ExtOperandKind{ExtGReg, ExtGReg, ExtPReg}
	// The predicated unary and governed shapes take their predicate in the
	// middle position, exactly as their encoders read it; the plain
	// three-vector shape takes three vectors and stands apart from them.
	case ExtFormZUnary, ExtFormZGov:
		return []ExtOperandKind{ExtZReg, ExtPReg, ExtZReg}
	case ExtFormVectorsZm:
		return []ExtOperandKind{ExtZReg, ExtZReg, ExtZReg}
	case ExtFormZPredicatedSource:
		return []ExtOperandKind{ExtZReg, ExtZReg, ExtPReg, ExtZReg}
	case ExtFormZImmediateSource:
		return []ExtOperandKind{ExtImm, ExtZReg, ExtZReg}
	case ExtFormZSelect:
		return []ExtOperandKind{ExtZReg, ExtZReg, ExtPReg, ExtZReg}
	case ExtFormZMove, ExtFormZMoveBare, ExtFormZUnpack:
		return []ExtOperandKind{ExtZReg, ExtZReg}
	case ExtFormZFromGeneral:
		return []ExtOperandKind{ExtGReg, ExtZReg}
	case ExtFormZLastReg:
		return []ExtOperandKind{ExtZReg, ExtPReg, ExtGReg}
	case ExtFormZReadBack:
		return []ExtOperandKind{ExtZReg, ExtZReg, ExtZReg}
	case ExtFormZSameReg:
		return []ExtOperandKind{ExtZReg, ExtZReg}
	case ExtFormCTerm:
		return []ExtOperandKind{ExtGReg, ExtGReg}
	case ExtFormCountP:
		return []ExtOperandKind{ExtPReg, ExtPReg, ExtGReg}
	case ExtFormCountPn:
		return []ExtOperandKind{ExtPReg, ExtGReg}
	case ExtFormCountPnVec:
		return []ExtOperandKind{ExtPReg, ExtZReg}
	case ExtFormShiftImmPred, ExtFormShiftImmPredRight:
		return []ExtOperandKind{ExtImm, ExtZReg, ExtPReg, ExtZReg}
	case ExtFormShiftImmXar:
		// The extract and narrow carries no predicate: the three sources
		// and the read-back destination all spell vectors.
		return []ExtOperandKind{ExtImm, ExtZReg, ExtZReg, ExtZReg}
	case ExtFormShiftImmNarrow, ExtFormShiftImmWide, ExtFormShiftImmSame:
		return []ExtOperandKind{ExtImm, ExtZReg, ExtZReg}
	case ExtFormShiftImmLeft:
		return []ExtOperandKind{ExtImm, ExtZReg, ExtZReg}
	case ExtFormMulAcc:
		return []ExtOperandKind{ExtZReg, ExtZReg, ExtPReg, ExtZReg}
	case ExtFormShiftImmNarrowDual:
		return []ExtOperandKind{ExtImm, ExtZReg, ExtZReg}
	case ExtFormCountPnW:
		return []ExtOperandKind{ExtGReg, ExtPReg, ExtGReg}
	case ExtFormReduce:
		return []ExtOperandKind{ExtZReg, ExtPReg, ExtVReg}
	case ExtFormReduceReadBack:
		return []ExtOperandKind{ExtZReg, ExtVReg, ExtPReg, ExtVReg}
	case ExtFormSveLoad:
		return []ExtOperandKind{ExtSveMem, ExtPReg, ExtZReg}
	case ExtFormSveStore:
		return []ExtOperandKind{ExtZReg, ExtPReg, ExtSveMem}
	case ExtFormNarrow, ExtFormShiftWide, ExtFormLongMul:
		return []ExtOperandKind{ExtZReg, ExtZReg, ExtZReg}
	case ExtFormVLArith:
		return []ExtOperandKind{ExtImm, ExtGReg, ExtGReg}
	case ExtFormVLRead:
		return []ExtOperandKind{ExtImm, ExtGReg}
	case ExtFormConvert:
		return []ExtOperandKind{ExtZReg, ExtPReg, ExtZReg}
	case ExtFormThreeSource:
		// The bitwise three-source form spells the read-back destination
		// twice and encodes it once: four vectors, no predicate.
		return []ExtOperandKind{ExtZReg, ExtZReg, ExtZReg, ExtZReg}
	case ExtFormMulPred:
		return []ExtOperandKind{ExtZReg, ExtZReg, ExtPReg, ExtZReg}
	case ExtFormCompare, ExtFormCompareWide:
		// The compare writes a predicate: the fourth position is the
		// destination predicate, not a vector, as encodeCompare reads it.
		return []ExtOperandKind{ExtZReg, ExtZReg, ExtPReg, ExtPReg}
	case ExtFormQuadReduce:
		return []ExtOperandKind{ExtZReg, ExtPReg, ExtVReg}
	case ExtFormSveLoadMulti:
		return []ExtOperandKind{ExtSveMem, ExtPNReg, ExtZReg}
	case ExtFormSveStoreMulti:
		return []ExtOperandKind{ExtZReg, ExtPNReg, ExtSveMem}
	case ExtFormSvePrefetch:
		return []ExtOperandKind{ExtSveMem, ExtPReg, ExtImm}
	case ExtFormZCopyScalar:
		return []ExtOperandKind{ExtGReg, ExtPReg, ExtZReg}
	case ExtFormZCopyImm:
		return []ExtOperandKind{ExtImm, ExtPReg, ExtZReg}
	case ExtFormZDupIndexed:
		return []ExtOperandKind{ExtZReg, ExtZReg}
	case ExtFormZDupImm, ExtFormZDupMask:
		return []ExtOperandKind{ExtImm, ExtZReg}
	case ExtFormZExt:
		return []ExtOperandKind{ExtImm, ExtZReg, ExtZReg, ExtZReg}
	case ExtFormZExtList:
		return []ExtOperandKind{ExtImm, ExtZReg, ExtZReg}
	case ExtFormPExt, ExtFormPExtList:
		return []ExtOperandKind{ExtPNReg, ExtPReg}
	case ExtFormFPConvert:
		return []ExtOperandKind{ExtZReg, ExtPReg, ExtZReg}
	case ExtFormZConvList:
		return []ExtOperandKind{ExtZReg, ExtZReg}
	case ExtFormZConvert:
		return []ExtOperandKind{ExtZReg, ExtZReg}
	case ExtFormFPImmPred:
		return []ExtOperandKind{ExtFImm, ExtZReg, ExtPReg, ExtZReg}
	case ExtFormFPImmCompare:
		return []ExtOperandKind{ExtFImm, ExtZReg, ExtPReg, ExtPReg}
	case ExtFormFPImmCopy:
		return []ExtOperandKind{ExtFImm, ExtPReg, ExtZReg}
	case ExtFormFPImmDup:
		return []ExtOperandKind{ExtFImm, ExtZReg}
	case ExtFormFPComplexAdd, ExtFormFPComplexMul:
		return []ExtOperandKind{ExtImm, ExtZReg, ExtZReg, ExtPReg, ExtZReg}
	case ExtFormFPComplexMulIdx, ExtFormFPTmad:
		return []ExtOperandKind{ExtImm, ExtZReg, ExtZReg, ExtZReg}
	case ExtFormZMad:
		return []ExtOperandKind{ExtZReg, ExtZReg, ExtPReg, ExtZReg}
	case ExtFormZLogicalSource:
		return []ExtOperandKind{ExtImm, ExtZReg, ExtZReg}
	case ExtFormWidenMul:
		return []ExtOperandKind{ExtZReg, ExtZReg, ExtZReg}
	case ExtFormExtractNarrow:
		return []ExtOperandKind{ExtZReg, ExtZReg}
	case ExtFormAccLong:
		return []ExtOperandKind{ExtZReg, ExtPReg, ExtZReg}
	case ExtFormAddWide:
		return []ExtOperandKind{ExtZReg, ExtZReg, ExtZReg}
	case ExtFormIndexed:
		return []ExtOperandKind{ExtZReg, ExtZReg, ExtZReg}
	case ExtFormIndexedRot, ExtFormRotateVec:
		return []ExtOperandKind{ExtImm, ExtZReg, ExtZReg, ExtZReg}
	case ExtFormCAdd:
		return []ExtOperandKind{ExtImm, ExtZReg, ExtZReg, ExtZReg}
	case ExtFormCompareImm:
		return []ExtOperandKind{ExtImm, ExtZReg, ExtPReg, ExtPReg}
	case ExtFormLastScalarV:
		return []ExtOperandKind{ExtZReg, ExtPReg, ExtVReg}
	case ExtFormLastScalarR:
		return []ExtOperandKind{ExtZReg, ExtPReg, ExtGReg}
	case ExtFormCLastScalarR:
		return []ExtOperandKind{ExtZReg, ExtGReg, ExtPReg, ExtGReg}
	case ExtFormCLastScalarV:
		return []ExtOperandKind{ExtZReg, ExtVReg, ExtPReg, ExtVReg}
	case ExtFormInsertScalarV:
		return []ExtOperandKind{ExtVReg, ExtZReg}
	case ExtFormInsertScalarR:
		return []ExtOperandKind{ExtGReg, ExtZReg}
	case ExtFormIndexVec:
		return []ExtOperandKind{ExtGReg, ExtGReg, ExtZReg}
	case ExtFormWhileList:
		return []ExtOperandKind{ExtGReg, ExtGReg, ExtPReg}
	case ExtFormWhileVL:
		return []ExtOperandKind{ExtImm, ExtGReg, ExtGReg, ExtPNReg}
	// The predicate-move forms list {vector, predicate} as the shape of
	// their first-registered direction; the row with the direction bit set
	// at bit 16 swaps the two, so the static per-form list cannot name
	// both orders and the reverse rows' rejections answer with the first
	// order's complaint.  The encoders own the truth; kindScore only ties
	// the diagnostic, never the encoding.
	case ExtFormPMov:
		return []ExtOperandKind{ExtZReg, ExtPReg}
	case ExtFormPMovIndexed:
		return []ExtOperandKind{ExtZReg, ExtPReg}
	case ExtFormZAdr:
		return []ExtOperandKind{ExtSveMem, ExtZReg}
	case ExtFormZLuti:
		return []ExtOperandKind{ExtZReg, ExtZReg, ExtZReg}
	case ExtFormZTbl:
		return []ExtOperandKind{ExtZReg, ExtZReg, ExtZReg}
	case ExtFormZSpliceRead:
		return []ExtOperandKind{ExtZReg, ExtZReg, ExtPReg, ExtZReg}
	case ExtFormZSpliceList:
		return []ExtOperandKind{ExtZReg, ExtPReg, ExtZReg}
	case ExtFormZAesMulti:
		return []ExtOperandKind{ExtZReg, ExtZReg, ExtZReg}
	case ExtFormCountPnVL:
		return []ExtOperandKind{ExtImm, ExtPNReg, ExtGReg}
	case ExtFormPredSpillLoad:
		return []ExtOperandKind{ExtSveMem, ExtPReg}
	case ExtFormPredSpillStore:
		return []ExtOperandKind{ExtPReg, ExtSveMem}
	case ExtFormVecSpillLoad:
		return []ExtOperandKind{ExtSveMem, ExtZReg}
	case ExtFormVecSpillStore:
		return []ExtOperandKind{ExtZReg, ExtSveMem}
	case ExtFormZPairMul:
		return []ExtOperandKind{ExtZReg, ExtZReg, ExtZReg}
	case ExtFormNone:
		return nil
	default:
		return nil
	}
}

// String returns a short label for the form, for diagnostics.
func (f ExtForm) String() string {
	switch f {
	case ExtFormVectors:
		return "unpredicated vectors"
	case ExtFormPredicated:
		return "predicated (merging)"
	case ExtFormImmediate:
		return "unsigned immediate"
	case ExtFormSignedImmediate:
		return "signed immediate"
	case ExtFormAmdVec3:
		return "three vectors"
	case ExtFormAmdVec3Half:
		return "three vectors, half-width destination"
	case ExtFormAmdVec2:
		return "two vectors"
	case ExtFormAmdVec2Half:
		return "two vectors, half-width destination"
	case ExtFormAmdVec2Wide:
		return "two vectors, half-width source"
	case ExtFormAmdVec2Quarter:
		return "two vectors, quarter-width source"
	case ExtFormAmdVec2ToQuarter:
		return "two vectors, quarter-width destination"
	case ExtFormAmdMask2:
		return "two vectors into an opmask"
	case ExtFormAmdVecGprVec:
		return "vector, general register, vector"
	case ExtFormAmdGprVec:
		return "general register, vector"
	case ExtFormAmdVecGpr:
		return "vector, general register"
	case ExtFormAmdVec3Imm:
		return "immediate, three vectors"
	case ExtFormAmdMask2Imm:
		return "immediate, two vectors into an opmask"
	case ExtFormAmdVec2Imm:
		return "immediate and two vectors"
	case ExtFormAmdMask1Imm:
		return "immediate and a vector into an opmask"
	case ExtFormAmdMemVec:
		return "memory into a vector"
	case ExtFormAmdVecMem:
		return "a vector into memory"
	case ExtFormAmdGprMem:
		return "a general register into memory"
	case ExtFormAmdMemGpr:
		return "memory into a general register"
	case ExtFormAmdGpr2Mem:
		return "two general registers into memory"
	case ExtFormAmdEvexGprMem:
		return "a general register into memory over EVEX"
	case ExtFormAmdApxSrcRm:
		return "a general register and an r/m destination over APX"
	case ExtFormAmdApxRmDest:
		return "an r/m source into a general register over APX"
	case ExtFormAmdApxImmRm:
		return "an immediate and an r/m destination over APX"
	case ExtFormAmdApxRm:
		return "a flag-suppressed r/m operand"
	case ExtFormAmdApxVvvvDest:
		return "two sources into a vvvv destination over APX"
	case ExtFormAmdApxNddSrcRm:
		return "two sources into a plain vvvv destination over APX"
	case ExtFormAmdApxNddRmSrc:
		return "an r/m source, a register source and a vvvv destination over APX"
	case ExtFormAmdApxNddImmRm:
		return "an immediate, an r/m source and a vvvv destination over APX"
	case ExtFormAmdApxNddRm:
		return "a plain new-data-destination r/m operand"
	case ExtFormAmdApxNddCount:
		return "a count, an r/m source and a vvvv destination over APX"
	case ExtFormAmdNone:
		return "no operands"
	case ExtFormAmdRm16:
		return "a 16-bit register or memory"
	case ExtFormAmdRm64:
		return "a 64-bit r/m register"
	case ExtFormAmdMem8:
		return "an m8 memory operand"
	case ExtFormPredicateLogical:
		return "predicate logical"
	case ExtFormPredicateSelect:
		return "predicate select"
	case ExtFormPredicateLogicalDest:
		return "predicate logical, shared destination"
	case ExtFormPredicateBreak:
		return "break"
	case ExtFormPredicateBreakZero:
		return "break, zeroing"
	case ExtFormPredicatePermute:
		return "predicate permutation"
	case ExtFormPredicateFirst:
		return "predicate first"
	case ExtFormPredicateNext:
		return "predicate next"
	case ExtFormPredicateOne:
		return "single predicate"
	case ExtFormPredicateWrite:
		return "single source predicate"
	case ExtFormPredicateFFRRead:
		return "FFR read"
	case ExtFormPredicateMove:
		return "predicate move"
	case ExtFormPredicateUnpack:
		return "predicate unpack"
	case ExtFormPredicateTest:
		return "predicate test"
	case ExtFormWhile:
		return "while compare"
	case ExtFormPredicateCounter:
		return "counter predicate"
	case ExtFormVectorsZm:
		return "unpredicated vectors, Zm first"
	case ExtFormZUnary:
		return "predicated vector"
	case ExtFormZPredicatedSource:
		return "predicated vector with source"
	case ExtFormZImmediateSource:
		return "immediate with source"
	case ExtFormZSelect:
		return "vector select"
	case ExtFormZGov:
		return "governed compact"
	case ExtFormZMove:
		return "vector move"
	case ExtFormZMoveBare:
		return "bare vector move"
	case ExtFormZUnpack:
		return "vector unpack"
	case ExtFormZFromGeneral:
		return "general into vector"
	case ExtFormZLastReg:
		return "last element to register"
	case ExtFormZReadBack:
		return "crypto vector, destination read back"
	case ExtFormZSameReg:
		return "crypto vector in place"
	case ExtFormCTerm:
		return "loop terminator"
	case ExtFormCountP:
		return "count to a register"
	case ExtFormCountPn:
		return "counter step, result dropped"
	case ExtFormCountPnVec:
		return "counter step on a vector"
	case ExtFormShiftImmPred:
		return "predicated shift by immediate"
	case ExtFormShiftImmNarrow:
		return "narrowing shift by immediate"
	case ExtFormShiftImmWide:
		return "widening shift by immediate"
	case ExtFormShiftImmSame:
		return "same-size shift by immediate"
	case ExtFormShiftImmPredRight:
		return "predicated right shift by immediate"
	case ExtFormShiftImmLeft:
		return "unpredicated left shift by immediate"
	case ExtFormShiftImmXar:
		return "three-source extract and narrow"
	case ExtFormMulAcc:
		return "predicated multiply-accumulate"
	case ExtFormShiftImmNarrowDual:
		return "dual-register narrowing shift by immediate"
	case ExtFormCountPnW:
		return "counter step to a register"
	case ExtFormReduce:
		return "reduction to a SIMD register"
	case ExtFormReduceReadBack:
		return "accumulating reduction, destination read back"
	case ExtFormSveLoad:
		return "gather load"
	case ExtFormSveStore:
		return "scatter store"
	case ExtFormNarrow:
		return "narrowing two-to-one"
	case ExtFormQuadReduce:
		return "quadword reduction"
	case ExtFormShiftWide:
		return "wide shift"
	case ExtFormThreeSource:
		return "three-source bitwise"
	case ExtFormConvert:
		return "widening convert"
	case ExtFormMulPred:
		return "multiply-accumulate"
	case ExtFormLongMul:
		return "lengthened multiply"
	case ExtFormCompare:
		return "compare to a predicate"
	case ExtFormCompareWide:
		return "wide compare to a predicate"
	case ExtFormVLArith:
		return "vector-length arithmetic"
	case ExtFormVLRead:
		return "vector-length read"
	case ExtFormSveLoadMulti:
		return "multi-vector gather load"
	case ExtFormSveStoreMulti:
		return "multi-vector scatter store"
	case ExtFormSvePrefetch:
		return "SVE prefetch"
	case ExtFormZCopyScalar:
		return "scalar copy into a vector"
	case ExtFormZCopyImm:
		return "immediate copy into a vector"
	case ExtFormZDupIndexed:
		return "indexed duplication"
	case ExtFormZDupImm:
		return "immediate duplication"
	case ExtFormZDupMask:
		return "logical-mask duplication"
	case ExtFormZExt:
		return "byte extract"
	case ExtFormZExtList:
		return "byte extract over a list"
	case ExtFormPExt:
		return "predicate extract"
	case ExtFormPExtList:
		return "predicate extract to a list"
	case ExtFormFPConvert:
		return "floating-point precision conversion"
	case ExtFormZConvList:
		return "conversion from a register pair"
	case ExtFormZConvert:
		return "unpredicated width-pair conversion"
	case ExtFormFPImmPred:
		return "floating-point immediate, predicated"
	case ExtFormFPImmCompare:
		return "floating-point compare against zero"
	case ExtFormFPImmCopy:
		return "floating-point copy of a constant"
	case ExtFormFPImmDup:
		return "floating-point duplication of a constant"
	case ExtFormFPComplexAdd:
		return "complex add against a rotated source"
	case ExtFormFPComplexMul:
		return "complex multiply-accumulate, predicated"
	case ExtFormFPComplexMulIdx:
		return "complex multiply-accumulate by an indexed element"
	case ExtFormFPTmad:
		return "triangular multiply-add against a rotated source"
	case ExtFormZMad:
		return "integer multiply-accumulate"
	case ExtFormZLogicalSource:
		return "bitwise immediate"
	case ExtFormWidenMul:
		return "widening multiply"
	case ExtFormExtractNarrow:
		return "narrowing extract"
	case ExtFormAccLong:
		return "pairwise accumulating lengthen"
	case ExtFormAddWide:
		return "add wide"
	case ExtFormIndexed:
		return "indexed multiply"
	case ExtFormIndexedRot:
		return "rotated indexed multiply"
	case ExtFormRotateVec:
		return "rotated multiply by vector"
	case ExtFormCAdd:
		return "rotated complex add"
	case ExtFormCompareImm:
		return "compare against an immediate"
	case ExtFormLastScalarV:
		return "last element to a SIMD register"
	case ExtFormLastScalarR:
		return "last element to a general register"
	case ExtFormCLastScalarR:
		return "conditional last element to a general register"
	case ExtFormCLastScalarV:
		return "conditional last element to a SIMD register"
	case ExtFormInsertScalarV:
		return "insert a SIMD scalar"
	case ExtFormInsertScalarR:
		return "insert a general-register scalar"
	case ExtFormIndexVec:
		return "element index construction"
	case ExtFormWhileList:
		return "while comparison to a predicate pair"
	case ExtFormWhileVL:
		return "vector-length-multiplied while comparison"
	case ExtFormPMov:
		return "whole-predicate move"
	case ExtFormPMovIndexed:
		return "indexed predicate move"
	case ExtFormZAdr:
		return "vector-plus-vector address"
	case ExtFormZLuti:
		return "table lookup"
	case ExtFormZTbl:
		return "table extract"
	case ExtFormZSpliceRead:
		return "splice, destination read back"
	case ExtFormZSpliceList:
		return "splice over a register pair"
	case ExtFormZAesMulti:
		return "multi-vector AES round"
	case ExtFormCountPnVL:
		return "vector-length-multiplied predicate count"
	case ExtFormPredSpillLoad:
		return "predicate spill read"
	case ExtFormPredSpillStore:
		return "predicate spill write"
	case ExtFormVecSpillLoad:
		return "vector spill read"
	case ExtFormVecSpillStore:
		return "vector spill write"
	case ExtFormZPairMul:
		return "polynomial multiply over a register pair"
	case ExtFormNone:
		return "no operands"
	default:
		return "unknown form"
	}
}

// ExtFeature names the architecture feature an extended instruction belongs
// to.  The field is metadata: the assembler offers every instruction it
// registers, and a feature check is the caller's decision, not the encoder's.
type ExtFeature string

// The features the arm64 layer covers.
const (
	ExtFeatureSVE    ExtFeature = "sve"
	ExtFeatureSVE2   ExtFeature = "sve2"
	ExtFeatureSVE2p1 ExtFeature = "sve2p1"
	// ExtFeatureSVE2p2 names the Armv9.4 SVE2.2 wave, carried today by the
	// SVE lookup-table instructions.  The DDI decodes those with the
	// FEAT_LUT gate, (FEAT_SVE2 || FEAT_SME2) && FEAT_LUT; the binutils-gdb
	// 2.46.1 table classes them as LUT_SVE2 rows.
	ExtFeatureSVE2p2 ExtFeature = "sve2p2"
	// ExtFeatureSVE2p3 names the Armv9.5 SVE2.3 wave, carried today by the
	// absolute-difference accumulate pair.  The binutils-gdb 2.46.1 table
	// gates these with FEAT_SVE2p3 || FEAT_SME2p3; the Go toolchain corpus
	// does not reach the wave at all.
	ExtFeatureSVE2p3 ExtFeature = "sve2p3"
	ExtFeatureSME2   ExtFeature = "sme2"

	// The feature tags below name the per-row gate macros of the published
	// binutils-gdb 2.46.1 aarch64-tbl.h table, read row by row against the
	// encodings this layer registers: the floating-point dot and matrix
	// wall, the AES multi-register rounds, the partitioned-arithmetic
	// pointer forms.  A wave label (sve2p1 and friends) would round a
	// FEAT-specific gate down to a generation, so the wall rows ride the
	// gate itself.  The Ref of every row carrying one of these names the
	// macro verbatim; the gate, not the wave, is the oracle.
	ExtFeatureFP8FMA   ExtFeature = "fp8fma"    // FP8FMA_SVE_INSNC, FEAT_FP8FMA
	ExtFeatureFP8DOT2  ExtFeature = "fp8dot2"   // FP8DOT2_SVE_INSNC, FEAT_FP8DOT2
	ExtFeatureFP8DOT4  ExtFeature = "fp8dot4"   // FP8DOT4_SVE_INSNC, FEAT_FP8DOT4
	ExtFeatureF16F32MM ExtFeature = "f16f32mm"  // SVE_F16F32MM_INSN, FEAT_SVE_F16F32MM
	ExtFeatureF16MM    ExtFeature = "f16mm"     // F16MM_SVE2p2_INSN, FEAT_F16MM
	ExtFeatureF8F32MM  ExtFeature = "f8f32mm"   // F8F32MM_SVE2_INSN, FEAT_F8F32MM
	ExtFeatureF8F16MM  ExtFeature = "f8f16mm"   // F8F16MM_SVE2_INSN, FEAT_F8F16MM
	ExtFeatureF32MM    ExtFeature = "f32matmul" // F32MATMUL_SVE_INSNC, FEAT_F32MM
	ExtFeatureF64MM    ExtFeature = "f64matmul" // F64MATMUL_SVE_INSNC, FEAT_F64MM
	ExtFeatureBFloat16 ExtFeature = "bf16"      // BFLOAT16_SVE_INSNC, FEAT_BF16, B16B16_SVE2_INSNC, FEAT_SVE_B16B16, and SVE_BFSCALE_INSN, FEAT_SVE_BFSCALE, for the halfword-only forms
	ExtFeatureSVEAES2  ExtFeature = "aes2"      // SVE_AES2_INSN, the SVE2.2 multi-register AES and pair PMULL gate
	ExtFeatureCPA      ExtFeature = "cpa"       // CPA_SVE_INSNC, FEAT_CPA partitioned pointer arithmetic
	ExtFeatureI8MM     ExtFeature = "i8mm"      // INT8MATMUL_SVE_INSNC, FEAT_I8MM int8 matrix-multiply gate
)

// ExtImm8Kind names the imm8-control layout an amd64 extended entry carries
// in its immediate operand.  The kind drives the validation at encode time:
// a value the manual reserves is an error, never a silent mis-encoding.
type ExtImm8Kind uint8

// The imm8-control layouts, ExtImm8None first as the zero value an entry
// without an immediate carries.
const (
	// ExtImm8None marks a form that takes no immediate operand.
	ExtImm8None ExtImm8Kind = iota
	// ExtImm8ScaleRound is the fraction-bits-plus-round-control layout of
	// VRNDSCALESH and VREDUCESH: imm8[7:4] carries the number of fraction
	// bits M, imm8[3] the precision-exception control, imm8[2] the rounding
	// mode source and imm8[1:0] the rounding mode.  Every byte encodes.
	ExtImm8ScaleRound
	// ExtImm8GetMant is the mantissa-extraction control of VGETMANTSH:
	// imm8[3:2] the sign control, imm8[1:0] the normalisation interval,
	// and imm8[7:4] reserved, which must encode as zero.
	ExtImm8GetMant
	// ExtImm8CmpPredicate is the comparison-predicate control of VCMPSH:
	// imm8[4:0] names one of the 32 predicates and the bits above are
	// masked away by the hardware, so every byte encodes.
	ExtImm8CmpPredicate
)

// String returns a short label for the imm8-control layout, for diagnostics.
func (k ExtImm8Kind) String() string {
	switch k {
	case ExtImm8ScaleRound:
		return "fraction bits and round control"
	case ExtImm8GetMant:
		return "mantissa extraction control"
	case ExtImm8CmpPredicate:
		return "comparison predicate"
	default:
		return "no immediate"
	}
}

// ExtInstr is one extended instruction: the metadata a lookup needs and the
// encoding as data.  Word holds the fixed bits of the 32-bit encoding with
// every operand field and the size field zero; the form says which fields the
// operands fill; the size field receives the arrangement's bits at encode
// time.  Ref names the manual entry the encoding is transcribed from, the
// golden source in place of a toolchain oracle.
type ExtInstr struct {
	Name    string   // upper-case mnemonic
	Summary string   // one line of hover documentation
	Word    uint32   // fixed encoding bits, operand fields zero
	Form    ExtForm  // operand shape
	Size    ExtField // element-size field the arrangement fills
	// Feature names the architecture gate the row was audited against:
	// either an SVE generation or one of the per-row binutils gate tags
	// listed beside the ExtFeature constants.
	Feature ExtFeature
	// Ref names the manual entry and, where the audit read it, the
	// binutils-gdb gate macro that admits the encoding.
	Ref string
	// Bytes is the amd64 encoding template: the EVEX prefix, opcode and
	// ModR/M byte of one form, with every register-derived bit zero.  The
	// vector length and the general-register width an entry encodes are read
	// back out of it at encode time.
	Bytes []byte
	// Wig records that the entry ignores the W bit in its general-register
	// position, so both 32-bit and 64-bit registers encode.
	Wig bool
	// Imm8 names the imm8-control layout the amd64 entry's immediate
	// operand carries, ExtImm8None when the form takes none.  The arm64
	// entries all carry the zero value.
	Imm8 ExtImm8Kind
	// Mem names the 1-based operand position that may carry a memory
	// operand beside the register the position normally takes: 2 on the
	// arithmetic whose second source the manual spells xmm3/m16, 1 on the
	// narrow BF16 convert whose source it spells m256/m512.  Zero means
	// the form takes registers alone.  The load and store shapes are forms
	// of their own, ExtFormAmdMemVec and ExtFormAmdVecMem, and need no
	// flag.  The arm64 entries all carry the zero value.
	Mem int
	// Bcast records that the entry's memory position takes the broadcast factor
	// broadcast beside the plain vector source, the SDM's m16bcst and
	// m32bcst spellings: one element the hardware splats across the lanes,
	// encoded as EVEX.b.  The packed arithmetic carries it; the scalar
	// forms and the full-width sources do not.  The arm64 entries all
	// carry the zero value.
	Bcast bool
	// Mask records that the entry's packed destination takes the write
	// mask, the SDM's the explicit K operand with the .Z tail: EVEX.aaa carries the masking
	// register and EVEX.z the zeroing bit.  The packed forms carry it; the
	// scalar forms, the compares without a vector destination, the
	// opmask-destination forms and the load and store shapes do not.  The
	// arm64 entries all carry the zero value.
	Mask bool
	// Elem names the byte size of one input element the amd64 entry's memory
	// position reads where it reads a narrow operand: the scalar shapes (m16,
	// m32, m64) scale their compressed displacement by it, and a broadcast
	// spelling reads one Elem-sized element beside the full-width vector the
	// plain shape reads, whose displacement the memory operand's vector width
	// scales.  Zero names the full-width vector shapes, which need no field.
	// The arm64 entries all carry the zero value.
	Elem int
	// ApxSlash names the ModR/M reg field an APX scalar row spells as a
	// slash rather than an operand: the add's immediate words ride /0,
	// the sub's /5, the NEG word /3 and the rotate /1, the INC word /0.
	// The plain new-data-destination immediate, one-source and count
	// forms lay it into the reg field; the two-source forms pass their
	// register operand there directly and carry no slash, and the
	// flag-suppressed rows read their own /0 as before.  Zero is the
	// value of every row without a slash of its own; the arm64 entries
	// all carry it.
	ApxSlash int
	// Er records that the entry's destination takes the embedded rounding
	// decoration, the .RNE through .RTZ tails the FP arithmetic
	// and the rounding conversions carry in their register forms: EVEX.b
	// selects the rounding context, EVEX.RC names the mode, and the memory
	// forms take none.  The arm64 entries all carry the zero value.
	Er bool
	// Sae records that the entry's destination takes the exception-suppression
	// decoration alone, the .SAE tail the minima, maxima, compares and
	// exponent extracts carry: no mode is named and EVEX.RC stays zero.  The
	// arm64 entries all carry the zero value.
	Sae bool
	// PgQual names the qualifier the row's governing predicate requires,
	// where the form takes one: merging, zeroing or either.  The toolchain
	// lays the two MOVPRFX spellings on distinct words (bit 16 names the
	// merging one), so the classes split into one row per qualifier and
	// Any stands as the metadata shape only.  Forms without such a
	// predicate ignore it.
	PgQual ExtQualifier
	// Arr fixes the one arrangement the row takes, where the class locks it
	// into the word (the .D-locked ZDUP and ZINSR general-register forms,
	// the .Q permutations).  ExtArrNone leaves the arrangement to the
	// operands and the size field.
	Arr ExtArrangement
	// Arr2 fixes the destination arrangement of a width-pair row whose
	// sources Arr locks and whose destination sits one or two steps away
	// (the widening multiply wall, the narrowing extracts).  The size bits
	// of those classes bake into the word itself.
	Arr2 ExtArrangement
	// Arrs restricts the arrangements a shared-size row accepts, as a
	// bitmask with bit 1<<ExtArrangement set for each arrangement the
	// class defines; zero leaves the form's own rules in charge.  A class
	// whose manual entry marks some sizes UNDEFINED (ZREVH takes .S and
	// .D alone, ZCLASTAW stops at .S) refuses the rest here rather than
	// encoding a word the architecture leaves undefined.
	Arrs uint8
	// Rot pins the rotation constant a complex-arithmetic row takes, in
	// degrees (0, 90, 180 or 270), baked into its class word; the encoder
	// checks the spelled immediate against it.  Zero means no rotation
	// operand.
	Rot int
	// The gather/scatter rows (ExtFormSveLoad and ExtFormSveStore) carry
	// their addressing mode as metadata: SveMode names the memory operand's
	// shape, SveShift the <<s scale the mode requires (for the
	// immediate-offset mode it is the access-size shift the displacement
	// divides by), and SveBase the element size the vector base must carry
	// (.S or .D where the mode takes a vector).  The list arrangement rides
	// Arr, locked per row: for the gathers it is part of the instruction's
	// identity, the offset index size.
	SveMode  uint8          // ExtMemNone or one of the ExtMem modes below
	SveShift int            // the required <<s, or the access-size shift
	SveBase  ExtArrangement // the vector base's element size, where it has one
	// ZAdrExt names the extension the SVE2.2 vector-plus-vector address row
	// bakes into its word, its identity among the three ZADR rows: UXTW or
	// SXTW on the extended rows, none on the plain row, whose bit 22 the
	// element size fills instead.  The values match ExtOperand.Extend's, so
	// the encoder and the refusal classifier compare the two directly, and
	// every row outside the class carries the zero value.
	ZAdrExt uint8 // 0 = none, 1 = UXTW, 2 = SXTW
	// Vex records that the amd64 entry encodes through the two-byte VEX
	// prefix the AVX extensions carry, not through EVEX: it lays its C4
	// word over five bytes, R/X/B inverted and the five-bit map in byte
	// one, W and vvvv complemented and L and pp in byte two.  A VEX row
	// takes no mask, broadcast or rounding decoration and no register
	// above 15, and its memory forms keep the classic displacement
	// choices no VEX word scales.  The rows that carry it are the amd64
	// AVX-VNNI, AVX-VNNI-INT8, AVX-VNNI-INT16, AVX-IFMA, AVXNECONVERT,
	// CMPCCXADD, SM3 and SM4 families, some a mnemonic's only row and
	// some beside the EVEX rows the AVX10 spellings add; the arm64
	// entries all carry the zero value.
	Vex bool
	// SrcArr names the first operand's arrangement of the rows whose
	// source and destination element sizes differ, the FP precision
	// conversions: Arr holds the destination's arrangement, SrcArr the
	// first operand's, and both bake into the row's word.  ExtArrNone
	// wherever the class carries one arrangement.
	SrcArr ExtArrangement
	// Swap marks the assembly-time aliases the SVE compares carry: the row
	// borrows its twin's word whole and crosses the two vector sources
	// into it, the first operand reaching the second-source field and the
	// second operand the first-source field, exactly the F_ALIAS pseudo the
	// toolchain's table lays over the reversed condition code.  The row is
	// invisible to the decoder: its word belongs to the earlier twin, the
	// sweep renders that one and the canonical spelling already says what
	// the crossed operands mean.  Only the compare rows carry it; every
	// other entry keeps the zero value.
	Swap bool
}

// The arm64 gather/scatter addressing modes, the values SveMode carries.
const (
	ExtMemNone         uint8 = iota // the row takes no SVE memory operand
	ExtMemPair                      // (Rn{<<s})(Rm), two general registers
	ExtMemVecOff                    // (Zn.T{<<s})(Rm), vector base, general offset
	ExtMemExt32                     // (Zn.S.UXTW{<<s})(Rm), extended 32-bit offsets
	ExtMemImm                       // imm(Zn.T), vector base, immediate offset
	ExtMemVecBase                   // (Zn.T), the vector base alone
	ExtMemGenVecOff                 // (Rm)(Zn.T), general offset, vector base
	ExtMemScalImm                   // imm(Rn|SP) or (Rn|SP), scalar base, imm5 offset
	ExtMemScalVL                    // (±VL*n)(Rn|SP), scalar base, imm4 times VL
	ExtMemVecModOff                 // (Zn.T.mod{<<s})(Rm), modified vector offset
	ExtMemScalVLMulti               // (±VL*n)(Rn|SP), as ExtMemScalVL, list-scaled
	ExtMemScalVLStruct              // (±VL*n)(Rn|SP), as ExtMemScalVL, structure-scaled
	ExtMemScalImm4                  // simm4(Rn|SP) or (Rn|SP), scalar base, signed imm4 at 19..16 times 1<<s
	ExtMemScalImm6                  // imm(Rn|SP) or (Rn|SP), scalar base, unsigned imm6 at 21..16 times 1<<s
	ExtMemScalVL6                   // (±VL*n)(Rn|SP), scalar base, signed imm6 at 21..16 times VL
)

// Encode assembles the operands into the 4 little-endian bytes of the
// instruction word.  The operand kinds, register ranges, arrangements and
// immediate ranges are validated against the form; an operand the class
// cannot carry is an error, never a silent mis-encoding.
func (in ExtInstr) Encode(ops []ExtOperand) ([]byte, error) {
	if len(ops) != in.Form.Arity() {
		return nil, fmt.Errorf("%s: the %s form takes %d operands, got %d",
			in.Name, in.Form, in.Form.Arity(), len(ops))
	}
	switch in.Form {
	case ExtFormVectors:
		return in.encodeVectors(ops)
	case ExtFormPredicated:
		return in.encodePredicated(ops)
	case ExtFormImmediate:
		return in.encodeImmediate(ops)
	case ExtFormSignedImmediate:
		return in.encodeSignedImmediate(ops)
	case ExtFormAmdVec3, ExtFormAmdVec3Half, ExtFormAmdVec2, ExtFormAmdVec2Half, ExtFormAmdMask2,
		ExtFormAmdVecGprVec, ExtFormAmdGprVec, ExtFormAmdVecGpr,
		ExtFormAmdVec3Imm, ExtFormAmdMask2Imm, ExtFormAmdMemVec, ExtFormAmdVecMem,
		ExtFormAmdVec2Wide, ExtFormAmdVec2Quarter, ExtFormAmdVec2ToQuarter,
		ExtFormAmdVec2Imm, ExtFormAmdMask1Imm, ExtFormAmdGprMem, ExtFormAmdMemGpr,
		ExtFormAmdGpr2Mem, ExtFormAmdNone, ExtFormAmdRm16, ExtFormAmdRm64,
		ExtFormAmdMem8, ExtFormAmdEvexGprMem, ExtFormAmdApxSrcRm,
		ExtFormAmdApxRmDest, ExtFormAmdApxImmRm, ExtFormAmdApxRm,
		ExtFormAmdApxVvvvDest, ExtFormAmdApxNddSrcRm, ExtFormAmdApxNddRmSrc,
		ExtFormAmdApxNddImmRm, ExtFormAmdApxNddRm, ExtFormAmdApxNddCount:
		return in.encodeAmd64(ops)
	case ExtFormPredicateLogical, ExtFormPredicateSelect:
		return in.encodePredicateLogical(ops)
	case ExtFormPredicateLogicalDest:
		return in.encodePredicateLogicalDest(ops)
	case ExtFormPredicateBreak, ExtFormPredicateBreakZero:
		return in.encodePredicateBreak(ops)
	case ExtFormPredicatePermute:
		return in.encodePredicatePermute(ops)
	case ExtFormPredicateFirst, ExtFormPredicateNext:
		return in.encodePredicateReadBack(ops)
	case ExtFormPredicateOne:
		return in.encodePredicateOne(ops)
	case ExtFormPredicateWrite:
		return in.encodePredicateWrite(ops)
	case ExtFormPredicateFFRRead:
		return in.encodePredicateFFRRead(ops)
	case ExtFormPredicateMove:
		return in.encodePredicateMove(ops)
	case ExtFormPredicateUnpack:
		return in.encodePredicateUnpack(ops)
	case ExtFormPredicateTest:
		return in.encodePredicateTest(ops)
	case ExtFormWhile:
		return in.encodeWhile(ops)
	case ExtFormPredicateCounter:
		return in.encodePredicateCounter(ops)
	case ExtFormZUnary:
		return in.encodeZUnary(ops)
	case ExtFormVectorsZm:
		return in.encodeVectorsZm(ops)
	case ExtFormZPredicatedSource:
		return in.encodeZPredicatedSource(ops)
	case ExtFormZImmediateSource:
		return in.encodeZImmediateSource(ops)
	case ExtFormZSelect:
		return in.encodeZSelect(ops)
	case ExtFormZGov:
		return in.encodeZGov(ops)
	case ExtFormZMove:
		return in.encodeZMove(ops)
	case ExtFormZMoveBare:
		return in.encodeZMoveBare(ops)
	case ExtFormZUnpack:
		return in.encodeZUnpack(ops)
	case ExtFormZFromGeneral:
		return in.encodeZFromGeneral(ops)
	case ExtFormZLastReg:
		return in.encodeZLastReg(ops)
	case ExtFormZReadBack:
		return in.encodeZReadBack(ops)
	case ExtFormZSameReg:
		return in.encodeZSameReg(ops)
	case ExtFormCTerm:
		return in.encodeCTerm(ops)
	case ExtFormCountP:
		return in.encodeCountP(ops)
	case ExtFormCountPn:
		return in.encodeCountPn(ops)
	case ExtFormCountPnVec:
		return in.encodeCountPnVec(ops)
	case ExtFormShiftImmPred:
		return in.encodeShiftImmPred(ops)
	case ExtFormShiftImmPredRight:
		return in.encodeShiftImmPredRight(ops)
	case ExtFormShiftImmNarrow:
		return in.encodeShiftImmNarrow(ops)
	case ExtFormShiftImmWide:
		return in.encodeShiftImmWide(ops)
	case ExtFormShiftImmSame:
		return in.encodeShiftImmSame(ops)
	case ExtFormShiftImmLeft:
		return in.encodeShiftImmLeft(ops)
	case ExtFormShiftImmXar:
		return in.encodeShiftImmXar(ops)
	case ExtFormMulAcc:
		return in.encodeMulAcc(ops)
	case ExtFormShiftImmNarrowDual:
		return in.encodeShiftImmNarrowDual(ops)
	case ExtFormSveLoadMulti:
		return in.encodeSveLoadMulti(ops)
	case ExtFormSveStoreMulti:
		return in.encodeSveStoreMulti(ops)
	case ExtFormSvePrefetch:
		return in.encodeSvePrefetch(ops)
	case ExtFormZCopyScalar:
		return in.encodeZCopyScalar(ops)
	case ExtFormZCopyImm:
		return in.encodeZCopyImm(ops)
	case ExtFormZDupIndexed:
		return in.encodeZDupIndexed(ops)
	case ExtFormZDupImm:
		return in.encodeZDupImm(ops)
	case ExtFormZDupMask:
		return in.encodeZDupMask(ops)
	case ExtFormZExt:
		return in.encodeZExt(ops)
	case ExtFormZExtList:
		return in.encodeZExtList(ops)
	case ExtFormPExt:
		return in.encodePExt(ops, false)
	case ExtFormPExtList:
		return in.encodePExt(ops, true)
	case ExtFormFPConvert:
		return in.encodeFPConvert(ops)
	case ExtFormZConvList:
		return in.encodeZConvList(ops)
	case ExtFormZConvert:
		return in.encodeZConvert(ops)
	case ExtFormFPImmPred:
		return in.encodeFPImmPred(ops)
	case ExtFormFPImmCompare:
		return in.encodeFPImmCompare(ops)
	case ExtFormFPImmCopy:
		return in.encodeFPImmCopy(ops)
	case ExtFormFPImmDup:
		return in.encodeFPImmDup(ops)
	case ExtFormFPComplexAdd:
		return in.encodeFPComplexAdd(ops)
	case ExtFormFPComplexMul:
		return in.encodeFPComplexMul(ops)
	case ExtFormFPComplexMulIdx:
		return in.encodeFPComplexMulIdx(ops)
	case ExtFormFPTmad:
		return in.encodeFPTmad(ops)
	case ExtFormZMad:
		return in.encodeZMad(ops)
	case ExtFormZLogicalSource:
		return in.encodeZLogicalSource(ops)
	case ExtFormWidenMul:
		return in.encodeWidenMul(ops)
	case ExtFormExtractNarrow:
		return in.encodeExtractNarrow(ops)
	case ExtFormAccLong:
		return in.encodeAccLong(ops)
	case ExtFormAddWide:
		return in.encodeAddWide(ops)
	case ExtFormIndexed:
		return in.encodeIndexed(ops, 0)
	case ExtFormIndexedRot:
		return in.encodeIndexed(ops, 1)
	case ExtFormRotateVec:
		return in.encodeRotateVec(ops)
	case ExtFormCAdd:
		return in.encodeCAdd(ops)
	case ExtFormCompareImm:
		return in.encodeCompareImm(ops)
	case ExtFormLastScalarV:
		return in.encodeLastScalar(ops, true)
	case ExtFormLastScalarR:
		return in.encodeLastScalar(ops, false)
	case ExtFormCLastScalarR:
		return in.encodeCLastScalar(ops, false)
	case ExtFormCLastScalarV:
		return in.encodeCLastScalar(ops, true)
	case ExtFormInsertScalarV:
		return in.encodeInsertScalar(ops, true)
	case ExtFormInsertScalarR:
		return in.encodeInsertScalar(ops, false)
	case ExtFormIndexVec:
		return in.encodeIndexVec(ops)
	case ExtFormWhileList:
		return in.encodeWhileList(ops)
	case ExtFormWhileVL:
		return in.encodeWhileVL(ops)
	case ExtFormPMov:
		return in.encodePMov(ops)
	case ExtFormPMovIndexed:
		return in.encodePMovIndexed(ops)
	case ExtFormZAdr:
		return in.encodeZAdr(ops)
	case ExtFormZLuti:
		return in.encodeZLuti(ops)
	case ExtFormZTbl:
		return in.encodeZTbl(ops)
	case ExtFormZSpliceRead:
		return in.encodeZSpliceRead(ops)
	case ExtFormZSpliceList:
		return in.encodeZSpliceList(ops)
	case ExtFormZAesMulti:
		return in.encodeZAesMulti(ops)
	case ExtFormCountPnVL:
		return in.encodeCountPnVL(ops)
	case ExtFormPredSpillLoad:
		return in.encodePredSpill(ops, true)
	case ExtFormPredSpillStore:
		return in.encodePredSpill(ops, false)
	case ExtFormVecSpillLoad:
		return in.encodeVecSpill(ops, true)
	case ExtFormVecSpillStore:
		return in.encodeVecSpill(ops, false)
	case ExtFormZPairMul:
		return in.encodeZPairMul(ops)
	case ExtFormCountPnW:
		return in.encodeCountPnW(ops)
	case ExtFormReduce:
		return in.encodeReduce(ops)
	case ExtFormReduceReadBack:
		return in.encodeReduceReadBack(ops)
	case ExtFormSveLoad:
		return in.encodeSveLoad(ops)
	case ExtFormSveStore:
		return in.encodeSveStore(ops)
	case ExtFormNarrow:
		return in.encodeNarrow(ops)
	case ExtFormQuadReduce:
		return in.encodeQuadReduce(ops)
	case ExtFormShiftWide:
		return in.encodeShiftWide(ops)
	case ExtFormThreeSource:
		return in.encodeThreeSource(ops)
	case ExtFormConvert:
		return in.encodeConvert(ops)
	case ExtFormMulPred:
		return in.encodeMulPred(ops)
	case ExtFormLongMul:
		return in.encodeLongMul(ops)
	case ExtFormCompare:
		return in.encodeCompare(ops)
	case ExtFormCompareWide:
		return in.encodeCompare(ops)
	case ExtFormVLArith:
		return in.encodeVLArith(ops)
	case ExtFormVLRead:
		return in.encodeVLRead(ops)
	case ExtFormNone:
		if len(ops) != 0 {
			return nil, fmt.Errorf("%s: the %s form takes no operands, got %d",
				in.Name, in.Form, len(ops))
		}
		return extWordLE(in.Word), nil
	default:
		return nil, fmt.Errorf("%s: unknown form %d", in.Name, in.Form)
	}
}

// encodeVectors fills the unpredicated three-vector form: Zn, Zm, Zd, all
// under one required arrangement the row either shares with every operand or
// locks, in which case the word carries its size bits and no size field is
// written.
func (in ExtInstr) encodeVectors(ops []ExtOperand) ([]byte, error) {
	for i, op := range ops {
		if err := in.zVector(op, i+1); err != nil {
			return nil, err
		}
	}
	var size uint32
	if in.Arr == ExtArrNone {
		var err error
		size, err = in.sharedSize(ops[0].Arr, ops[1].Arr, ops[2].Arr)
		if err != nil {
			return nil, err
		}
	}
	word := in.Word
	word = extSet(word, extFieldRn, uint32(ops[0].Reg))
	word = extSet(word, extFieldRm, uint32(ops[1].Reg))
	word = extSet(word, extFieldRd, uint32(ops[2].Reg))
	if size != 0 {
		word = extSet(word, in.Size, size)
	}
	return extWordLE(word), nil
}

// encodePredicated fills the governed destructive form: Zm, Pg/M, Zdn.  The
// predicate is a 3-bit field, the merging qualifier alone, and carries no
// arrangement suffix in this class.
func (in ExtInstr) encodePredicated(ops []ExtOperand) ([]byte, error) {
	zm, pg, zdn := ops[0], ops[1], ops[2]
	if zm.Kind != ExtZReg {
		return nil, fmt.Errorf("%s: operand 1 wants a scalable vector register, got %s",
			in.Name, zm.Kind)
	}
	if zm.Reg < 0 || zm.Reg > 31 {
		return nil, fmt.Errorf("%s: operand 1 is Z%d, outside Z0-Z31", in.Name, zm.Reg)
	}
	if pg.Kind != ExtPReg {
		return nil, fmt.Errorf("%s: operand 2 wants a predicate register, got %s",
			in.Name, pg.Kind)
	}
	if pg.Reg < 0 || pg.Reg > 7 {
		return nil, fmt.Errorf("%s: operand 2 is P%d, outside P0-P7 in this class", in.Name, pg.Reg)
	}
	if pg.Qual != ExtQualMerging {
		return nil, fmt.Errorf("%s: operand 2 wants the merging qualifier /M, got %q",
			in.Name, pg.Qual)
	}
	if pg.Arr != ExtArrNone {
		return nil, fmt.Errorf("%s: the governing predicate carries no arrangement suffix, got %s",
			in.Name, pg.Arr)
	}
	if zdn.Kind != ExtZReg {
		return nil, fmt.Errorf("%s: operand 3 wants a scalable vector register, got %s",
			in.Name, zdn.Kind)
	}
	if zdn.Reg < 0 || zdn.Reg > 31 {
		return nil, fmt.Errorf("%s: operand 3 is Z%d, outside Z0-Z31", in.Name, zdn.Reg)
	}
	if zm.Arr != zdn.Arr {
		return nil, fmt.Errorf("%s: operands 1 and 3 carry arrangements %s and %s, they must match",
			in.Name, zm.Arr, zdn.Arr)
	}
	size, ok := zdn.Arr.sizeBits()
	if !ok {
		return nil, fmt.Errorf("%s: arrangement %s has no size encoding in this class", in.Name, zdn.Arr)
	}
	word := in.Word
	word = extSet(word, extFieldRn, uint32(zm.Reg))
	word = extSet(word, extFieldPg, uint32(pg.Reg))
	word = extSet(word, extFieldRd, uint32(zdn.Reg))
	word = extSet(word, in.Size, size)
	return extWordLE(word), nil
}

// encodeImmediate fills the add/subtract immediate form: imm{, LSL #8}, Zdn.
// The class encodes an unsigned imm8 with one shift bit, so a bare multiple
// of 256 derives the shift the way the GNU assembler canonicalises it.
func (in ExtInstr) encodeImmediate(ops []ExtOperand) ([]byte, error) {
	imm, zdn := ops[0], ops[1]
	imm8, sh, err := in.addSubImmediate(imm, zdn.Arr)
	if err != nil {
		return nil, err
	}
	word := in.Word
	word = extSet(word, extFieldImm8, uint32(imm8))
	if sh != 0 {
		word = extSet(word, extFieldSh, 1)
	}
	word, err = in.setDestAndSize(word, zdn)
	if err != nil {
		return nil, err
	}
	return extWordLE(word), nil
}

// encodeSignedImmediate fills the multiply immediate form: simm8, Zdn, with
// no shift bit in the class.
func (in ExtInstr) encodeSignedImmediate(ops []ExtOperand) ([]byte, error) {
	imm, zdn := ops[0], ops[1]
	if imm.Kind != ExtImm {
		return nil, fmt.Errorf("%s: operand 1 wants an immediate, got %s", in.Name, imm.Kind)
	}
	if imm.HasShift {
		return nil, fmt.Errorf("%s: the signed immediate class takes no shift", in.Name)
	}
	if imm.Imm < -128 || imm.Imm > 127 {
		return nil, fmt.Errorf("%s: immediate %d is outside the signed 8-bit range -128..127",
			in.Name, imm.Imm)
	}
	word := in.Word
	word = extSet(word, extFieldImm8, uint32(imm.Imm))
	word, err := in.setDestAndSize(word, zdn)
	if err != nil {
		return nil, err
	}
	return extWordLE(word), nil
}

// addSubImmediate resolves the immediate operand of the add/subtract
// immediate class into its imm8 and shift bit: a spelled shift is validated
// as written, a bare multiple of 256 (on .H, .S or .D) derives one.
func (in ExtInstr) addSubImmediate(op ExtOperand, arr ExtArrangement) (imm8, sh int, err error) {
	if op.Kind != ExtImm {
		return 0, 0, fmt.Errorf("%s: operand 1 wants an immediate, got %s", in.Name, op.Kind)
	}
	switch {
	case op.HasShift:
		if op.Shift != 0 && op.Shift != 8 {
			return 0, 0, fmt.Errorf("%s: the shift amount must be 0 or 8, got %d", in.Name, op.Shift)
		}
		if arr == ExtArrB && op.Shift != 0 {
			return 0, 0, fmt.Errorf("%s: arrangement .B takes no shift", in.Name)
		}
		if op.Imm < 0 || op.Imm > 255 {
			return 0, 0, fmt.Errorf("%s: immediate %d is outside the unsigned 8-bit range 0..255",
				in.Name, op.Imm)
		}
		return int(op.Imm), op.Shift, nil
	case op.Imm >= 0 && op.Imm <= 255:
		return int(op.Imm), 0, nil
	case arr != ExtArrB && op.Imm >= 256 && op.Imm <= 255<<8 && op.Imm%256 == 0:
		// A bare multiple of 256 rides the shift bit, 65280 = 255<<8 included.
		return int(op.Imm / 256), 8, nil
	default:
		return 0, 0, fmt.Errorf("%s: immediate %d is not an unsigned imm8%s, nor a multiple of 256 the shift bit can carry",
			in.Name, op.Imm, arr.shiftNote())
	}
}

// shiftNote describes where a shifted constant is expressible, for the
// immediate range error.
func (arr ExtArrangement) shiftNote() string {
	if arr == ExtArrB {
		return " (and .B takes no shifted constant)"
	}
	return " (a multiple of 256 up to 65280 shifts)"
}

// predicateOperand validates one predicate operand: its kind, its register
// range and, when want is non-empty, the one arrangement the class takes.
func (in ExtInstr) predicateOperand(op ExtOperand, position int, lo, hi int, want ExtArrangement) error {
	if op.Kind != ExtPReg {
		return fmt.Errorf("%s: operand %d wants a predicate register, got %s",
			in.Name, position, op.Kind)
	}
	if op.Reg < lo || op.Reg > hi {
		return fmt.Errorf("%s: operand %d is P%d, outside P%d-P%d in this class",
			in.Name, position, op.Reg, lo, hi)
	}
	if op.List != 0 {
		return fmt.Errorf("%s: operand %d carries a %d predicate list, which this form does not take",
			in.Name, position, op.List)
	}
	if want != ExtArrNone && op.Arr != want {
		return fmt.Errorf("%s: operand %d carries arrangement %s, want %s",
			in.Name, position, op.Arr, want)
	}
	return nil
}

// encodePredicateLogical fills the four-operand predicate logical form:
// Pm.B, Pn.B, Pg{qualifier}, Pd.B.  Pm, Pn and Pd take P0-P15; the
// governing predicate takes P0-P15 in its four-bit field, and its qualifier
// is zeroing for the logical operations and bare for PSEL, which the form
// distinguishes.
func (in ExtInstr) encodePredicateLogical(ops []ExtOperand) ([]byte, error) {
	pm, pn, pg, pd := ops[0], ops[1], ops[2], ops[3]
	if err := in.predicateOperand(pm, 1, 0, 15, ExtArrB); err != nil {
		return nil, err
	}
	if err := in.predicateOperand(pn, 2, 0, 15, ExtArrB); err != nil {
		return nil, err
	}
	// The governing predicate carries its qualifier in place of an
	// arrangement (P1.Z), so the form judges the qualifier below.
	if err := in.predicateOperand(pg, 3, 0, 15, ExtArrNone); err != nil {
		return nil, err
	}
	if pg.Arr != ExtArrNone {
		return nil, fmt.Errorf("%s: the governing predicate carries no arrangement suffix, got %s",
			in.Name, pg.Arr)
	}
	if err := in.predicateOperand(pd, 4, 0, 15, ExtArrB); err != nil {
		return nil, err
	}
	wantQual := ExtQualZeroing
	if in.Form == ExtFormPredicateSelect {
		wantQual = ExtQualNone
	}
	if pg.Qual != wantQual {
		if wantQual == ExtQualNone {
			return nil, fmt.Errorf("%s: operand 3 takes no qualifier, got %q",
				in.Name, pg.Qual)
		}
		return nil, fmt.Errorf("%s: operand 3 wants the zeroing qualifier, got %q",
			in.Name, pg.Qual)
	}
	word := in.Word
	// The first source rides bits 16..19: the class leaves the four-bit
	// slot to the register number.
	word = extSet(word, extFieldPm, uint32(pm.Reg))
	word = extSet(word, extFieldPn4, uint32(pn.Reg))
	word = extSet(word, extFieldPgW, uint32(pg.Reg))
	word = extSet(word, extFieldPd, uint32(pd.Reg))
	return extWordLE(word), nil
}

// encodePredicateLogicalDest fills the break form whose first operand is the
// destination read back: Pdm.B, Pn.B, Pg/Z, Pdm.B.  The encoding carries the
// register once, so operands 1 and 4 must name the same register.
func (in ExtInstr) encodePredicateLogicalDest(ops []ExtOperand) ([]byte, error) {
	pdm, pn, pg := ops[0], ops[1], ops[2]
	if err := in.predicateOperand(pdm, 1, 0, 15, ExtArrB); err != nil {
		return nil, err
	}
	if err := in.predicateOperand(pn, 2, 0, 15, ExtArrB); err != nil {
		return nil, err
	}
	if err := in.predicateOperand(pg, 3, 0, 15, ExtArrNone); err != nil {
		return nil, err
	}
	if pg.Arr != ExtArrNone {
		return nil, fmt.Errorf("%s: the governing predicate carries no arrangement suffix, got %s",
			in.Name, pg.Arr)
	}
	if err := in.predicateOperand(ops[3], 4, 0, 15, ExtArrB); err != nil {
		return nil, err
	}
	if pg.Qual != ExtQualZeroing {
		return nil, fmt.Errorf("%s: operand 3 wants the zeroing qualifier, got %q",
			in.Name, pg.Qual)
	}
	if ops[3].Reg != pdm.Reg {
		return nil, fmt.Errorf("%s: operands 1 and 4 are the same register Pdm, got P%d and P%d",
			in.Name, pdm.Reg, ops[3].Reg)
	}
	word := in.Word
	word = extSet(word, extFieldPn, uint32(pn.Reg))
	word = extSet(word, extFieldPgW, uint32(pg.Reg))
	word = extSet(word, extFieldPd, uint32(pdm.Reg))
	return extWordLE(word), nil
}

// encodePredicateBreak fills the three-operand break form: Pn.B, Pg{qual},
// Pd.B.  The governing predicate is the wide four-bit field (P0-P15); the
// plain break accepts the merging or the zeroing qualifier, the S variant
// the zeroing alone.
func (in ExtInstr) encodePredicateBreak(ops []ExtOperand) ([]byte, error) {
	pn, pg, pd := ops[0], ops[1], ops[2]
	if err := in.predicateOperand(pn, 1, 0, 15, ExtArrB); err != nil {
		return nil, err
	}
	if err := in.predicateOperand(pg, 2, 0, 15, ExtArrNone); err != nil {
		return nil, err
	}
	if err := in.predicateOperand(pd, 3, 0, 15, ExtArrB); err != nil {
		return nil, err
	}
	switch {
	case pg.Qual == ExtQualZeroing:
	case pg.Qual == ExtQualMerging && in.Form == ExtFormPredicateBreak:
	default:
		return nil, fmt.Errorf("%s: operand 2 wants the zeroing qualifier%s, got %q",
			in.Name, mergingNote(in.Form), pg.Qual)
	}
	word := in.Word
	word = extSet(word, extFieldPn, uint32(pn.Reg))
	word = extSet(word, extFieldPgW, uint32(pg.Reg))
	word = extSet(word, extFieldPd, uint32(pd.Reg))
	return extWordLE(word), nil
}

// mergingNote describes the qualifier rule of a break form, for the error.
func mergingNote(f ExtForm) string {
	if f == ExtFormPredicateBreak {
		return " or the merging qualifier"
	}
	return ""
}

// encodePredicatePermute fills the predicate permutation form: Pm.T, Pn.T,
// Pd.T under one shared arrangement, which feeds the size field.
func (in ExtInstr) encodePredicatePermute(ops []ExtOperand) ([]byte, error) {
	pm, pn, pd := ops[0], ops[1], ops[2]
	if err := in.predicateOperand(pm, 1, 0, 15, ExtArrNone); err != nil {
		return nil, err
	}
	if err := in.predicateOperand(pn, 2, 0, 15, ExtArrNone); err != nil {
		return nil, err
	}
	if err := in.predicateOperand(pd, 3, 0, 15, ExtArrNone); err != nil {
		return nil, err
	}
	size, err := in.sharedSize(pm.Arr, pn.Arr, pd.Arr)
	if err != nil {
		return nil, err
	}
	word := in.Word
	word = extSet(word, extFieldPm, uint32(pm.Reg))
	word = extSet(word, extFieldPn, uint32(pn.Reg))
	word = extSet(word, extFieldPd, uint32(pd.Reg))
	word = extSet(word, in.Size, size)
	return extWordLE(word), nil
}

// encodePredicateReadBack fills the destination-read-back forms of PFIRST
// and PNEXT: Pdn{.B or .T}, Pg or Pv (bare), Pdn.  Operands 1 and 3 name the
// same register; PNEXT carries the size field, PFIRST is .B alone.
func (in ExtInstr) encodePredicateReadBack(ops []ExtOperand) ([]byte, error) {
	pdn, pg := ops[0], ops[1]
	if err := in.predicateOperand(pdn, 1, 0, 15, ExtArrNone); err != nil {
		return nil, err
	}
	if err := in.predicateOperand(pg, 2, 0, 15, ExtArrNone); err != nil {
		return nil, err
	}
	if err := in.predicateOperand(ops[2], 3, 0, 15, ExtArrNone); err != nil {
		return nil, err
	}
	if pg.Arr != ExtArrNone {
		return nil, fmt.Errorf("%s: operand 2 carries no arrangement suffix, got %s",
			in.Name, pg.Arr)
	}
	if pg.Qual != ExtQualNone {
		return nil, fmt.Errorf("%s: operand 2 takes no qualifier, got %q", in.Name, pg.Qual)
	}
	if ops[2].Reg != pdn.Reg || ops[2].Arr != pdn.Arr {
		return nil, fmt.Errorf("%s: operands 1 and 3 are the same register Pdn, got P%d and P%d",
			in.Name, pdn.Reg, ops[2].Reg)
	}
	var size uint32
	if in.Form == ExtFormPredicateNext {
		var ok bool
		size, ok = pdn.Arr.sizeBits()
		if !ok {
			return nil, fmt.Errorf("%s: arrangement %s has no size encoding in this class",
				in.Name, pdn.Arr)
		}
	} else if pdn.Arr != ExtArrB {
		return nil, fmt.Errorf("%s: operand 1 carries arrangement %s, want .B",
			in.Name, pdn.Arr)
	}
	word := in.Word
	word = extSet(word, extFieldPn, uint32(pg.Reg))
	word = extSet(word, extFieldPd, uint32(pdn.Reg))
	if size != 0 {
		word = extSet(word, in.Size, size)
	}
	return extWordLE(word), nil
}

// encodePredicateOne fills the single-predicate form: Pd.B, destination in
// the four-bit field.
func (in ExtInstr) encodePredicateOne(ops []ExtOperand) ([]byte, error) {
	if err := in.predicateOperand(ops[0], 1, 0, 15, ExtArrB); err != nil {
		return nil, err
	}
	word := extSet(in.Word, extFieldPd, uint32(ops[0].Reg))
	return extWordLE(word), nil
}

// encodePredicateWrite fills WRFFR's single-source form: Pn.B in the
// five-bit source slot.
func (in ExtInstr) encodePredicateWrite(ops []ExtOperand) ([]byte, error) {
	if err := in.predicateOperand(ops[0], 1, 0, 15, ExtArrB); err != nil {
		return nil, err
	}
	word := extSet(in.Word, extFieldPn, uint32(ops[0].Reg))
	return extWordLE(word), nil
}

// encodePredicateFFRRead fills the predicated first-fault read: Pg/Z, Pd.B.
// The first operand is the mask the read passes through, so it sits in the
// five-bit source slot, not in a governing-predicate field.
func (in ExtInstr) encodePredicateFFRRead(ops []ExtOperand) ([]byte, error) {
	pg, pd := ops[0], ops[1]
	if err := in.predicateOperand(pg, 1, 0, 15, ExtArrNone); err != nil {
		return nil, err
	}
	if err := in.predicateOperand(pd, 2, 0, 15, ExtArrB); err != nil {
		return nil, err
	}
	if pg.Qual != ExtQualZeroing {
		return nil, fmt.Errorf("%s: operand 1 wants the zeroing qualifier, got %q",
			in.Name, pg.Qual)
	}
	word := in.Word
	word = extSet(word, extFieldPn, uint32(pg.Reg))
	word = extSet(word, extFieldPd, uint32(pd.Reg))
	return extWordLE(word), nil
}

// encodePredicateMove fills the predicate reverse: Pn.T, Pd.T under one
// shared arrangement.
func (in ExtInstr) encodePredicateMove(ops []ExtOperand) ([]byte, error) {
	pn, pd := ops[0], ops[1]
	if err := in.predicateOperand(pn, 1, 0, 15, ExtArrNone); err != nil {
		return nil, err
	}
	if err := in.predicateOperand(pd, 2, 0, 15, ExtArrNone); err != nil {
		return nil, err
	}
	size, err := in.sharedSize(pn.Arr, pd.Arr)
	if err != nil {
		return nil, err
	}
	word := in.Word
	word = extSet(word, extFieldPn, uint32(pn.Reg))
	word = extSet(word, extFieldPd, uint32(pd.Reg))
	word = extSet(word, in.Size, size)
	return extWordLE(word), nil
}

// encodePredicateUnpack fills the predicate unpack: Pn.B, Pd.H, both
// arrangements fixed by the class.
func (in ExtInstr) encodePredicateUnpack(ops []ExtOperand) ([]byte, error) {
	pn, pd := ops[0], ops[1]
	if err := in.predicateOperand(pn, 1, 0, 15, ExtArrB); err != nil {
		return nil, err
	}
	if err := in.predicateOperand(pd, 2, 0, 15, ExtArrH); err != nil {
		return nil, err
	}
	word := in.Word
	word = extSet(word, extFieldPn, uint32(pn.Reg))
	word = extSet(word, extFieldPd, uint32(pd.Reg))
	return extWordLE(word), nil
}

// encodePredicateTest fills PTEST: Pn.B, Pg (bare), no destination.
func (in ExtInstr) encodePredicateTest(ops []ExtOperand) ([]byte, error) {
	pn, pg := ops[0], ops[1]
	if err := in.predicateOperand(pn, 1, 0, 15, ExtArrB); err != nil {
		return nil, err
	}
	if err := in.predicateOperand(pg, 2, 0, 15, ExtArrNone); err != nil {
		return nil, err
	}
	if pg.Qual != ExtQualNone {
		return nil, fmt.Errorf("%s: operand 2 takes no qualifier, got %q", in.Name, pg.Qual)
	}
	word := in.Word
	word = extSet(word, extFieldPn, uint32(pn.Reg))
	word = extSet(word, extFieldPgW, uint32(pg.Reg))
	return extWordLE(word), nil
}

// encodeWhile fills the while-compare form: Rm, Rn, Pd.T, the arrangement
// feeding the size field.  The general registers run R0-R30; the class takes
// no stack pointer and no zero register spelling.
func (in ExtInstr) encodeWhile(ops []ExtOperand) ([]byte, error) {
	rm, rn, pd := ops[0], ops[1], ops[2]
	for i, op := range []ExtOperand{rm, rn} {
		if op.Kind != ExtGReg {
			return nil, fmt.Errorf("%s: operand %d wants a general register, got %s",
				in.Name, i+1, op.Kind)
		}
		if op.Reg < 0 || op.Reg > 30 {
			return nil, fmt.Errorf("%s: operand %d is R%d, outside R0-R30",
				in.Name, i+1, op.Reg)
		}
	}
	if err := in.predicateOperand(pd, 3, 0, 15, ExtArrNone); err != nil {
		return nil, err
	}
	size, ok := pd.Arr.sizeBits()
	if !ok {
		return nil, fmt.Errorf("%s: arrangement %s has no size encoding in this class",
			in.Name, pd.Arr)
	}
	word := in.Word
	word = extSet(word, extFieldRm, uint32(rm.Reg))
	word = extSet(word, extFieldPn, uint32(rn.Reg))
	word = extSet(word, extFieldPd, uint32(pd.Reg))
	word = extSet(word, in.Size, size)
	return extWordLE(word), nil
}

// encodePredicateCounter fills PTRUE's counter form: PNd.T, the
// predicate-as-counter destination spelled PN8-PN15 and encoded as reg-8.
func (in ExtInstr) encodePredicateCounter(ops []ExtOperand) ([]byte, error) {
	pnd := ops[0]
	if pnd.Kind != ExtPNReg {
		return nil, fmt.Errorf("%s: operand 1 wants a predicate-as-counter register, got %s",
			in.Name, pnd.Kind)
	}
	if pnd.Reg < 8 || pnd.Reg > 15 {
		return nil, fmt.Errorf("%s: operand 1 is PN%d, outside PN8-PN15", in.Name, pnd.Reg)
	}
	size, ok := pnd.Arr.sizeBits()
	if !ok {
		return nil, fmt.Errorf("%s: arrangement %s has no size encoding in this class",
			in.Name, pnd.Arr)
	}
	word := in.Word
	word = extSet(word, extFieldPnc, uint32(pnd.Reg-8))
	word = extSet(word, in.Size, size)
	return extWordLE(word), nil
}

// arrAllowed reports whether the row's Arrs mask admits the arrangement; a
// zero mask leaves the form's own rule in charge.
func (in ExtInstr) arrAllowed(a ExtArrangement) bool {
	return in.Arrs == 0 || in.Arrs&(uint8(1)<<a) != 0
}

// zVector validates one Z operand for the Z-alias classes: kind, range and
// the row's arrangement rule, shared when in.Arr is none, fixed otherwise.
// A lane index or a list length marks the indexed and range-list shapes,
// which only their own forms read; everywhere else they are refused rather
// than silently encoded without their extra bits.
func (in ExtInstr) zVector(op ExtOperand, position int) error {
	if op.Kind != ExtZReg {
		return fmt.Errorf("%s: operand %d wants a scalable vector register, got %s",
			in.Name, position, op.Kind)
	}
	if op.Reg < 0 || op.Reg > 31 {
		return fmt.Errorf("%s: operand %d is Z%d, outside Z0-Z31", in.Name, position, op.Reg)
	}
	if op.HasLane {
		return fmt.Errorf("%s: operand %d carries the lane index %d, which this form does not take",
			in.Name, position, op.Lane)
	}
	if op.List != 0 {
		return fmt.Errorf("%s: operand %d carries a %d register list, which this form does not take",
			in.Name, position, op.List)
	}
	if in.Arr != ExtArrNone {
		if op.Arr != in.Arr {
			return fmt.Errorf("%s: operand %d carries arrangement %s, want %s",
				in.Name, position, op.Arr, in.Arr)
		}
	} else if op.Arr == ExtArrNone {
		return fmt.Errorf("%s: operand %d carries no arrangement suffix", in.Name, position)
	} else if !in.arrAllowed(op.Arr) {
		return fmt.Errorf("%s: operand %d carries arrangement %s, which this class does not define",
			in.Name, position, op.Arr)
	}
	return nil
}

// zBare validates a Z operand that must carry no suffix at all (the bare
// MOVPRFX spelling).
func (in ExtInstr) zBare(op ExtOperand, position int) error {
	if op.Kind != ExtZReg {
		return fmt.Errorf("%s: operand %d wants a scalable vector register, got %s",
			in.Name, position, op.Kind)
	}
	if op.Reg < 0 || op.Reg > 31 {
		return fmt.Errorf("%s: operand %d is Z%d, outside Z0-Z31", in.Name, position, op.Reg)
	}
	if op.Arr != ExtArrNone {
		return fmt.Errorf("%s: operand %d takes no arrangement suffix, got %s",
			in.Name, position, op.Arr)
	}
	return nil
}

// zGov validates the bare governing predicate of the vector select: a wide
// four-bit predicate (P0-P15, the field at bits 13..10 that the ZSEL corpus
// line pins) with no suffix.  The compact, expand and last-element classes
// take the narrow P0-P7 form instead, which their encoders check directly.
func (in ExtInstr) zGov(op ExtOperand, position int) error {
	if op.Kind != ExtPReg {
		return fmt.Errorf("%s: operand %d wants a predicate register, got %s",
			in.Name, position, op.Kind)
	}
	if op.Reg < 0 || op.Reg > 15 {
		return fmt.Errorf("%s: operand %d is P%d, outside P0-P15 in this class",
			in.Name, position, op.Reg)
	}
	if op.Arr != ExtArrNone || op.Qual != ExtQualNone {
		return fmt.Errorf("%s: operand %d takes no suffix, got %s%s",
			in.Name, position, op.Arr, op.Qual)
	}
	return nil
}

// zSize returns the size encoding for a Z-alias arrangement: the shared
// arrangement when the row locks none, else nothing (the fixed arrangement
// rides the word's own bits).
func (in ExtInstr) zSize(arrs ...ExtArrangement) (uint32, error) {
	if in.Arr != ExtArrNone {
		return 0, nil
	}
	return in.sharedSize(arrs...)
}

// encodeZUnary fills the Z-alias unary predicated form: Zn.T, Pg{qual},
// Zd.T.  The row's PgQual says which qualifier the governing predicate
// takes; the arrangement is shared, or fixed where the row locks one.
func (in ExtInstr) encodeZUnary(ops []ExtOperand) ([]byte, error) {
	pn, pg, pd := ops[0], ops[1], ops[2]
	if err := in.zVector(pn, 1); err != nil {
		return nil, err
	}
	if err := in.zVector(pd, 3); err != nil {
		return nil, err
	}
	if err := in.predicateOperand(pg, 2, 0, 7, ExtArrNone); err != nil {
		return nil, err
	}
	if pg.Arr != ExtArrNone {
		return nil, fmt.Errorf("%s: the governing predicate carries no arrangement suffix, got %s",
			in.Name, pg.Arr)
	}
	switch {
	case pg.Qual == in.PgQual:
	case in.PgQual == ExtQualAny && (pg.Qual == ExtQualMerging || pg.Qual == ExtQualZeroing):
	default:
		if in.PgQual == ExtQualAny {
			return nil, fmt.Errorf("%s: operand 2 wants the merging or zeroing qualifier, got %q",
				in.Name, pg.Qual)
		}
		return nil, fmt.Errorf("%s: operand 2 wants the %s qualifier, got %q",
			in.Name, in.PgQual, pg.Qual)
	}
	size, err := in.zSize(pn.Arr, pd.Arr)
	if err != nil {
		return nil, err
	}
	word := in.Word
	word = extSet(word, extFieldPn, uint32(pn.Reg))
	word = extSet(word, extFieldPgN, uint32(pg.Reg))
	word = extSet(word, extFieldRd, uint32(pd.Reg))
	// The size field is written even when the arrangement encodes zero, so
	// the template's own size bits can never leak into the operand.
	word = extSet(word, in.Size, size)
	return extWordLE(word), nil
}

// encodeZPredicatedSource fills the Z-alias binary predicated form: Zm.T,
// Zdn.T, Pg/M, Zdn.T, the source copy spelled and equal to the destination.
// Zm rides the first-source slot at bits 9..5 and Zdn the destination slot;
// bits 16..20 carry the class opcode and stay clear of operands.
func (in ExtInstr) encodeZPredicatedSource(ops []ExtOperand) ([]byte, error) {
	zm, zdn, pg := ops[0], ops[1], ops[2]
	if err := in.zVector(zm, 1); err != nil {
		return nil, err
	}
	if err := in.zVector(zdn, 2); err != nil {
		return nil, err
	}
	if err := in.predicateOperand(pg, 3, 0, 7, ExtArrNone); err != nil {
		return nil, err
	}
	if pg.Arr != ExtArrNone {
		return nil, fmt.Errorf("%s: the governing predicate carries no arrangement suffix, got %s",
			in.Name, pg.Arr)
	}
	if err := in.zVector(ops[3], 4); err != nil {
		return nil, err
	}
	if want := in.PgQual; pg.Qual != want {
		return nil, fmt.Errorf("%s: operand 3 wants the %s qualifier, got %q",
			in.Name, want.String(), pg.Qual)
	}
	if ops[3].Reg != zdn.Reg || ops[3].Arr != zdn.Arr {
		return nil, fmt.Errorf("%s: operands 2 and 4 are the same register Zdn, got Z%d and Z%d",
			in.Name, zdn.Reg, ops[3].Reg)
	}
	size, err := in.zSize(zm.Arr, zdn.Arr)
	if err != nil {
		return nil, err
	}
	word := in.Word
	word = extSet(word, extFieldRn, uint32(zm.Reg))
	word = extSet(word, extFieldPgN, uint32(pg.Reg))
	word = extSet(word, extFieldRd, uint32(zdn.Reg))
	if size != 0 {
		word = extSet(word, in.Size, size)
	}
	return extWordLE(word), nil
}

// encodeZImmediateSource fills the Z-alias immediate form: imm{, LSL #8},
// Zdn.T, Zdn.T, the register encoded once from the repeated spelling.
func (in ExtInstr) encodeZImmediateSource(ops []ExtOperand) ([]byte, error) {
	imm, zdn := ops[0], ops[1]
	if imm.Kind != ExtImm {
		return nil, fmt.Errorf("%s: operand 1 wants an immediate, got %s", in.Name, imm.Kind)
	}
	if err := in.zVector(zdn, 2); err != nil {
		return nil, err
	}
	if err := in.zVector(ops[2], 3); err != nil {
		return nil, err
	}
	if ops[2].Reg != zdn.Reg || ops[2].Arr != zdn.Arr {
		return nil, fmt.Errorf("%s: operands 2 and 3 are the same register Zdn, got Z%d and Z%d",
			in.Name, zdn.Reg, ops[2].Reg)
	}
	imm8, sh, err := in.addSubImmediate(imm, zdn.Arr)
	if err != nil {
		return nil, err
	}
	size, err := in.zSize(zdn.Arr)
	if err != nil {
		return nil, err
	}
	word := in.Word
	word = extSet(word, extFieldImm8, uint32(imm8))
	if sh != 0 {
		word = extSet(word, extFieldSh, 1)
	}
	word = extSet(word, extFieldRd, uint32(zdn.Reg))
	if size != 0 {
		word = extSet(word, in.Size, size)
	}
	return extWordLE(word), nil
}

// encodeZSelect fills the vector select: Zm.T, Zn.T, Pv, Zd.T.
func (in ExtInstr) encodeZSelect(ops []ExtOperand) ([]byte, error) {
	zm, zn, pv, zd := ops[0], ops[1], ops[2], ops[3]
	if err := in.zVector(zm, 1); err != nil {
		return nil, err
	}
	if err := in.zVector(zn, 2); err != nil {
		return nil, err
	}
	if err := in.zVector(zd, 4); err != nil {
		return nil, err
	}
	if err := in.zGov(pv, 3); err != nil {
		return nil, err
	}
	size, err := in.zSize(zm.Arr, zn.Arr, zd.Arr)
	if err != nil {
		return nil, err
	}
	word := in.Word
	word = extSet(word, extFieldRm, uint32(zm.Reg))
	word = extSet(word, extFieldPn, uint32(zn.Reg))
	word = extSet(word, extFieldPgW, uint32(pv.Reg))
	word = extSet(word, extFieldRd, uint32(zd.Reg))
	if size != 0 {
		word = extSet(word, in.Size, size)
	}
	return extWordLE(word), nil
}

// encodeZGov fills the governed compact/expand: Zn.T, Pg, Zd.T.
func (in ExtInstr) encodeZGov(ops []ExtOperand) ([]byte, error) {
	pn, pg, zd := ops[0], ops[1], ops[2]
	if err := in.zVector(pn, 1); err != nil {
		return nil, err
	}
	if err := in.zVector(zd, 3); err != nil {
		return nil, err
	}
	// The governing predicate is narrow here, P0-P7 in the three bits the
	// toolchain's Pg encoder of this class takes; bit 13 belongs to the
	// class, never to the register.
	if err := in.predicateOperand(pg, 2, 0, 7, ExtArrNone); err != nil {
		return nil, err
	}
	if pg.Arr != ExtArrNone || pg.Qual != ExtQualNone {
		return nil, fmt.Errorf("%s: operand 2 takes no suffix, got %s%s", in.Name, pg.Arr, pg.Qual)
	}
	size, err := in.zSize(pn.Arr, zd.Arr)
	if err != nil {
		return nil, err
	}
	word := in.Word
	word = extSet(word, extFieldPn, uint32(pn.Reg))
	word = extSet(word, extFieldPgN, uint32(pg.Reg))
	word = extSet(word, extFieldRd, uint32(zd.Reg))
	if size != 0 {
		word = extSet(word, in.Size, size)
	}
	return extWordLE(word), nil
}

// encodeZMove fills the vector reverse: Zn.T, Zd.T, one shared arrangement.
func (in ExtInstr) encodeZMove(ops []ExtOperand) ([]byte, error) {
	pn, zd := ops[0], ops[1]
	if err := in.zVector(pn, 1); err != nil {
		return nil, err
	}
	if err := in.zVector(zd, 2); err != nil {
		return nil, err
	}
	size, err := in.zSize(pn.Arr, zd.Arr)
	if err != nil {
		return nil, err
	}
	word := in.Word
	word = extSet(word, extFieldPn, uint32(pn.Reg))
	word = extSet(word, extFieldRd, uint32(zd.Reg))
	if size != 0 {
		word = extSet(word, in.Size, size)
	}
	return extWordLE(word), nil
}

// encodeZMoveBare fills MOVPRFX's arrangement-less spelling: Zn, Zd.
func (in ExtInstr) encodeZMoveBare(ops []ExtOperand) ([]byte, error) {
	if err := in.zBare(ops[0], 1); err != nil {
		return nil, err
	}
	if err := in.zBare(ops[1], 2); err != nil {
		return nil, err
	}
	word := extSet(in.Word, extFieldPn, uint32(ops[0].Reg))
	word = extSet(word, extFieldRd, uint32(ops[1].Reg))
	return extWordLE(word), nil
}

// encodeVectorsZm fills the Z-alias three-vector form whose spelled order
// starts with Zm: ZADD Z7.D, Z23.D, Z13.D puts Zm in the second-source
// slot, Zn in the first-source slot and Zd in the destination.  Rows with
// a fixed arrangement validate it and leave the size bits to the word.
func (in ExtInstr) encodeVectorsZm(ops []ExtOperand) ([]byte, error) {
	for i, op := range ops {
		if err := in.zVector(op, i+1); err != nil {
			return nil, err
		}
	}
	var size uint32
	if in.Arr == ExtArrNone {
		var err error
		size, err = in.sharedSize(ops[0].Arr, ops[1].Arr, ops[2].Arr)
		if err != nil {
			return nil, err
		}
	}
	word := in.Word
	word = extSet(word, extFieldRm, uint32(ops[0].Reg))
	word = extSet(word, extFieldRn, uint32(ops[1].Reg))
	word = extSet(word, extFieldRd, uint32(ops[2].Reg))
	if size != 0 {
		word = extSet(word, in.Size, size)
	}
	return extWordLE(word), nil
}

// encodeZUnpack fills the vector unpack: Zn.Tb, Zd.T, the source .B, .H or
// .S and the destination exactly one size wider, which is the source's own
// tsz plus one; the size field rides the destination's arrangement.
func (in ExtInstr) encodeZUnpack(ops []ExtOperand) ([]byte, error) {
	pn, zd := ops[0], ops[1]
	if pn.Kind != ExtZReg {
		return nil, fmt.Errorf("%s: operand 1 wants a scalable vector register, got %s",
			in.Name, pn.Kind)
	}
	if pn.Reg < 0 || pn.Reg > 31 {
		return nil, fmt.Errorf("%s: operand 1 is Z%d, outside Z0-Z31", in.Name, pn.Reg)
	}
	if pn.Arr < ExtArrB || pn.Arr > ExtArrS {
		return nil, fmt.Errorf("%s: operand 1 carries arrangement %s, want .B, .H or .S",
			in.Name, pn.Arr)
	}
	if err := in.zVector(zd, 2); err != nil {
		return nil, err
	}
	if zd.Arr != pn.Arr+1 {
		return nil, fmt.Errorf("%s: operand 2 carries arrangement %s, want %s one element step above operand 1",
			in.Name, zd.Arr, pn.Arr+1)
	}
	size, err := in.zSize(zd.Arr)
	if err != nil {
		return nil, err
	}
	word := in.Word
	word = extSet(word, extFieldPn, uint32(pn.Reg))
	word = extSet(word, extFieldRd, uint32(zd.Reg))
	// The size field is written even when it encodes zero, so the
	// template's own bits can never leak into the operand.
	word = extSet(word, in.Size, size)
	return extWordLE(word), nil
}

// encodeZFromGeneral fills the general-into-vector forms, ZDUP and ZINSR:
// R, Zd.T with the arrangement locked by the row.
func (in ExtInstr) encodeZFromGeneral(ops []ExtOperand) ([]byte, error) {
	rn, zd := ops[0], ops[1]
	if rn.Kind != ExtGReg {
		return nil, fmt.Errorf("%s: operand 1 wants a general register, got %s", in.Name, rn.Kind)
	}
	if rn.Reg < 0 || rn.Reg > 30 {
		return nil, fmt.Errorf("%s: operand 1 is R%d, outside R0-R30", in.Name, rn.Reg)
	}
	if err := in.zVector(zd, 2); err != nil {
		return nil, err
	}
	word := extSet(in.Word, extFieldPn, uint32(rn.Reg))
	word = extSet(word, extFieldRd, uint32(zd.Reg))
	return extWordLE(word), nil
}

// encodeZLastReg fills the last-active-element to register: Zn.T, Pg, R.
func (in ExtInstr) encodeZLastReg(ops []ExtOperand) ([]byte, error) {
	pn, pg, rd := ops[0], ops[1], ops[2]
	if err := in.zVector(pn, 1); err != nil {
		return nil, err
	}
	// The governing predicate is narrow here too, P0-P7: the class fixes
	// bit 13, and a P8-P15 would write it, colliding with the compact and
	// expand words the toolchain never lets take one.
	if err := in.predicateOperand(pg, 2, 0, 7, ExtArrNone); err != nil {
		return nil, err
	}
	if pg.Arr != ExtArrNone || pg.Qual != ExtQualNone {
		return nil, fmt.Errorf("%s: operand 2 takes no suffix, got %s%s", in.Name, pg.Arr, pg.Qual)
	}
	if rd.Kind != ExtGReg {
		return nil, fmt.Errorf("%s: operand 3 wants a general register, got %s", in.Name, rd.Kind)
	}
	if rd.Reg < 0 || rd.Reg > 30 {
		return nil, fmt.Errorf("%s: operand 3 is R%d, outside R0-R30", in.Name, rd.Reg)
	}
	size, err := in.zSize(pn.Arr)
	if err != nil {
		return nil, err
	}
	word := in.Word
	word = extSet(word, extFieldPn, uint32(pn.Reg))
	word = extSet(word, extFieldPgN, uint32(pg.Reg))
	word = extSet(word, extFieldRd, uint32(rd.Reg))
	if size != 0 {
		word = extSet(word, in.Size, size)
	}
	return extWordLE(word), nil
}

// encodeZReadBack fills the SVE2 crypto form whose written order spells the
// destination twice: Zn.T, Zd.T, Zd.T (SM4E, AESD, AESE).  The row's
// arrangement is locked into the word; operands 2 and 3 name the same
// register and the encoding carries it once.
func (in ExtInstr) encodeZReadBack(ops []ExtOperand) ([]byte, error) {
	zn := ops[0]
	if err := in.zVector(zn, 1); err != nil {
		return nil, err
	}
	if err := in.zVector(ops[1], 2); err != nil {
		return nil, err
	}
	if err := in.zVector(ops[2], 3); err != nil {
		return nil, err
	}
	if ops[2].Reg != ops[1].Reg || ops[2].Arr != ops[1].Arr {
		return nil, fmt.Errorf("%s: operands 2 and 3 are the same register Zd, got Z%d and Z%d",
			in.Name, ops[1].Reg, ops[2].Reg)
	}
	word := in.Word
	word = extSet(word, extFieldRn, uint32(zn.Reg))
	word = extSet(word, extFieldRd, uint32(ops[1].Reg))
	return extWordLE(word), nil
}

// encodeZSameReg fills the in-place SVE2 AES form: Zd.T, Zd.T (AESIMC,
// AESMC), the register encoded once in the destination slot.
func (in ExtInstr) encodeZSameReg(ops []ExtOperand) ([]byte, error) {
	if err := in.zVector(ops[0], 1); err != nil {
		return nil, err
	}
	if err := in.zVector(ops[1], 2); err != nil {
		return nil, err
	}
	if ops[1].Reg != ops[0].Reg || ops[1].Arr != ops[0].Arr {
		return nil, fmt.Errorf("%s: operands 1 and 2 are the same register Zd, got Z%d and Z%d",
			in.Name, ops[0].Reg, ops[1].Reg)
	}
	return extWordLE(extSet(in.Word, extFieldRd, uint32(ops[0].Reg))), nil
}

// reg31Name spells how the thirty-first general-register slot was written.
func reg31Name(r uint8) string {
	switch r {
	case 1:
		return "ZR"
	case 2:
		return "RSP"
	default:
		return ""
	}
}

// generalOperand validates a general-register operand: R0-R30, or ZR or RSP
// where allow31 names the one spelling of the thirty-first slot the class
// takes.  A register outside the range is an error, never a wrap.
func (in ExtInstr) generalOperand(op ExtOperand, position int, allow31 uint8) error {
	if op.Kind != ExtGReg {
		return fmt.Errorf("%s: operand %d wants a general register, got %s",
			in.Name, position, op.Kind)
	}
	if op.Reg31 == 0 {
		if op.Reg < 0 || op.Reg > 30 {
			return fmt.Errorf("%s: operand %d is R%d, outside R0-R30",
				in.Name, position, op.Reg)
		}
		return nil
	}
	if op.Reg31 != allow31 {
		return fmt.Errorf("%s: operand %d wants %s here, got %s",
			in.Name, position, reg31Name(allow31), reg31Name(op.Reg31))
	}
	return nil
}

// encodeCTerm fills the SVE2 loop terminator: Rm, Rn, both in the standard
// five-bit slots, the zero register allowed in either.
func (in ExtInstr) encodeCTerm(ops []ExtOperand) ([]byte, error) {
	for i, op := range ops {
		if err := in.generalOperand(op, i+1, 1); err != nil {
			return nil, err
		}
	}
	word := in.Word
	word = extSet(word, extFieldRm, uint32(ops[0].Reg))
	word = extSet(word, extFieldRn, uint32(ops[1].Reg))
	return extWordLE(word), nil
}

// barePredicate validates a governing predicate of the counter and reduction
// classes: a plain P0-P15 with no suffix and no qualifier, the spelling the
// corpus writes between the source and the destination.
func (in ExtInstr) barePredicate(op ExtOperand, position, lo, hi int) error {
	if err := in.predicateOperand(op, position, lo, hi, ExtArrNone); err != nil {
		return err
	}
	if op.Arr != ExtArrNone {
		return fmt.Errorf("%s: operand %d carries no arrangement suffix, got %s",
			in.Name, position, op.Arr)
	}
	if op.Qual != ExtQualNone {
		return fmt.Errorf("%s: operand %d takes no qualifier, got %q",
			in.Name, position, op.Qual)
	}
	return nil
}

// encodeCountP fills the count form: Pn.T, Pg (bare), Rd.  The arrangement
// feeds the size field, Pg occupies the wide four-bit field and Pn the
// five-bit source slot.
func (in ExtInstr) encodeCountP(ops []ExtOperand) ([]byte, error) {
	pn, pg, rd := ops[0], ops[1], ops[2]
	if err := in.predicateOperand(pn, 1, 0, 15, ExtArrNone); err != nil {
		return nil, err
	}
	if err := in.barePredicate(pg, 2, 0, 15); err != nil {
		return nil, err
	}
	if err := in.generalOperand(rd, 3, 1); err != nil {
		return nil, err
	}
	size, ok := pn.Arr.sizeBits()
	if !ok {
		return nil, fmt.Errorf("%s: arrangement %s has no size encoding in this class",
			in.Name, pn.Arr)
	}
	word := in.Word
	word = extSet(word, extFieldPgW, uint32(pg.Reg))
	word = extSet(word, extFieldRn, uint32(pn.Reg))
	word = extSet(word, extFieldRd, uint32(rd.Reg))
	word = extSet(word, in.Size, size)
	return extWordLE(word), nil
}

// encodeCountPn fills the predicate-counter step whose scalar result the
// class drops: Pn.T, ZR.  The predicate occupies the four-bit field at bits
// 8..5 and its arrangement feeds the size field; the second operand is the
// zero register, the spelling that discards the count.
func (in ExtInstr) encodeCountPn(ops []ExtOperand) ([]byte, error) {
	pn, rd := ops[0], ops[1]
	if err := in.predicateOperand(pn, 1, 0, 15, ExtArrNone); err != nil {
		return nil, err
	}
	// The step writes its count into a general register; the corpus drops it
	// by spelling that register ZR, and the toolchain's own operand table
	// (inst_gen.go, Pm_T__Xdn over a_SPZGREG_Noop_Xdn05) takes R0-R30 and the
	// zero register alike.  RSP is the one thirty-first spelling it refuses:
	// measured on go1.27.3, "PDECP P0.B, RSP" is an illegal combination while
	// "PDECP P0.B, R0" lays down the row's template word.
	if err := in.generalOperand(rd, 2, 1); err != nil {
		return nil, err
	}
	size, ok := pn.Arr.sizeBits()
	if !ok {
		return nil, fmt.Errorf("%s: arrangement %s has no size encoding in this class",
			in.Name, pn.Arr)
	}
	word := in.Word
	word = extSet(word, extFieldPn4, uint32(pn.Reg))
	word = extSet(word, extFieldRd, uint32(rd.Reg))
	word = extSet(word, in.Size, size)
	return extWordLE(word), nil
}

// encodeCountPnVec fills the predicate-counter step on a vector: Pm.T,
// Zdn.T, the vector decremented in place by the predicate's active element
// count.  The predicate occupies the four-bit field at bits 8..5, the
// vector the destination slot, and the predicate's arrangement feeds the
// size field.
func (in ExtInstr) encodeCountPnVec(ops []ExtOperand) ([]byte, error) {
	pm, zdn := ops[0], ops[1]
	if err := in.predicateOperand(pm, 1, 0, 15, ExtArrNone); err != nil {
		return nil, err
	}
	if err := in.zVector(zdn, 2); err != nil {
		return nil, err
	}
	// The class encodes one size field the two arrangements share, and its
	// rows carry no .B spelling: the ladder runs .H, .S and .D alone.
	if pm.Arr == ExtArrB || zdn.Arr == ExtArrB {
		return nil, fmt.Errorf("%s: the predicate-counter class takes no .B arrangement, want .H, .S or .D",
			in.Name)
	}
	size, err := in.zSize(pm.Arr, zdn.Arr)
	if err != nil {
		return nil, err
	}
	word := in.Word
	word = extSet(word, extFieldPn4, uint32(pm.Reg))
	word = extSet(word, extFieldRd, uint32(zdn.Reg))
	word = extSet(word, in.Size, size)
	return extWordLE(word), nil
}

// shiftImmAmount validates the immediate shift operand against the closed
// range lo..hi and refuses the LSL spelling, which belongs to the
// immediate-constant classes and not to the shift-immediate ones.
func (in ExtInstr) shiftImmAmount(op ExtOperand, position, lo, hi int) (int, error) {
	if op.Kind != ExtImm {
		return 0, fmt.Errorf("%s: operand %d wants an immediate, got %s", in.Name, position, op.Kind)
	}
	if op.HasShift {
		return 0, fmt.Errorf("%s: the shift-immediate class takes no LSL shift", in.Name)
	}
	v := int(op.Imm)
	if v < lo || v > hi {
		return 0, fmt.Errorf("%s: shift amount %d is outside the range %d..%d in this class",
			in.Name, v, lo, hi)
	}
	return v, nil
}

// encodeShiftImmPred fills the predicated left shift by immediate: imm,
// Zdn.T, Pg/M, Zdn.T, the destination spelled twice and encoded once.
func (in ExtInstr) encodeShiftImmPred(ops []ExtOperand) ([]byte, error) {
	return in.encodeShiftImmPredC(ops, func(esize, v int) int { return esize + v })
}

// encodeShiftImmPredRight fills the predicated right shift by immediate,
// the right-shift counterpart of the predicated left shifts.
func (in ExtInstr) encodeShiftImmPredRight(ops []ExtOperand) ([]byte, error) {
	return in.encodeShiftImmPredC(ops, func(esize, v int) int { return 2*esize - v })
}

// encodeShiftImmPredC carries the predicated shift-by-immediate layout the
// left and right shifts share: the amount rides the class's tsz:imm3
// fields, C = dir(esize, amount), split imm3 into bits 7..5, the low tsz
// pair into bits 9..8 and the top tsz pair into bits 23..22, where the tsz
// bits spell the arrangement and stand in for the size field the class
// does not carry.
func (in ExtInstr) encodeShiftImmPredC(ops []ExtOperand, dir func(esize, v int) int) ([]byte, error) {
	imm, zdn, pg, zdn2 := ops[0], ops[1], ops[2], ops[3]
	if err := in.zVector(zdn, 2); err != nil {
		return nil, err
	}
	if _, ok := zdn.Arr.sizeBits(); !ok {
		return nil, fmt.Errorf("%s: arrangement %s has no size encoding in this class",
			in.Name, zdn.Arr)
	}
	esize := zdn.Arr.elemBits()
	v, err := in.shiftImmAmount(imm, 1, 1, esize-1)
	if err != nil {
		return nil, err
	}
	if err := in.predicateOperand(pg, 3, 0, 7, ExtArrNone); err != nil {
		return nil, err
	}
	if pg.Qual != ExtQualMerging {
		return nil, fmt.Errorf("%s: operand 3 wants the merging qualifier /M, got %q",
			in.Name, pg.Qual)
	}
	if err := in.zVector(zdn2, 4); err != nil {
		return nil, err
	}
	if zdn2.Reg != zdn.Reg || zdn2.Arr != zdn.Arr {
		return nil, fmt.Errorf("%s: operands 2 and 4 are the same register Zdn, got Z%d and Z%d",
			in.Name, zdn.Reg, zdn2.Reg)
	}
	c := dir(esize, v)
	word := in.Word
	word = extSet(word, extFieldImm3T5, uint32(c))
	word = extSet(word, extFieldTszM8, uint32(c>>3))
	word = extSet(word, extFieldTszH22W, uint32(c>>5))
	word = extSet(word, extFieldRd, uint32(zdn.Reg))
	word = extSet(word, extFieldPg, uint32(pg.Reg))
	return extWordLE(word), nil
}

// setShiftImmTsz16 ORs the three-vector tsz:imm3 chunks of c into the
// word: imm3 into bits 18..16, the low tsz pair into bits 20..19 and the
// top tsz pair into bits 23..22.
func setShiftImmTsz16(word uint32, c int) uint32 {
	word = extSet(word, extFieldImm3T16, uint32(c))
	word = extSet(word, extFieldTszM19, uint32(c>>3))
	word = extSet(word, extFieldTszH22W, uint32(c>>5))
	return word
}

// encodeShiftImmSame fills the same-size shift by immediate: imm, Zn.T,
// Zd.T, a right shift within one shared arrangement, the destination (or
// the read-modify-write accumulator) in the destination slot.  C = 2 x
// esize - amount over the shared element size.
func (in ExtInstr) encodeShiftImmSame(ops []ExtOperand) ([]byte, error) {
	imm, zn, zd := ops[0], ops[1], ops[2]
	if err := in.zVector(zn, 2); err != nil {
		return nil, err
	}
	if _, ok := zn.Arr.sizeBits(); !ok {
		return nil, fmt.Errorf("%s: arrangement %s has no size encoding in this class",
			in.Name, zn.Arr)
	}
	if err := in.zVector(zd, 3); err != nil {
		return nil, err
	}
	if zd.Arr != zn.Arr {
		return nil, fmt.Errorf("%s: operands 2 and 3 carry arrangements %s and %s, they must match",
			in.Name, zn.Arr, zd.Arr)
	}
	esize := zn.Arr.elemBits()
	v, err := in.shiftImmAmount(imm, 1, 1, esize-1)
	if err != nil {
		return nil, err
	}
	c := 2*esize - v
	word := setShiftImmTsz16(in.Word, c)
	word = extSet(word, extFieldRn, uint32(zn.Reg))
	word = extSet(word, extFieldRd, uint32(zd.Reg))
	return extWordLE(word), nil
}

// encodeShiftImmLeft fills the unpredicated left shift by immediate: imm,
// Zn.T, Zd.T, the left-shift counterpart of the same-size class, an amount
// of zero included.  C = esize + amount over the shared element size.
func (in ExtInstr) encodeShiftImmLeft(ops []ExtOperand) ([]byte, error) {
	imm, zn, zd := ops[0], ops[1], ops[2]
	if err := in.zVector(zn, 2); err != nil {
		return nil, err
	}
	if _, ok := zn.Arr.sizeBits(); !ok {
		return nil, fmt.Errorf("%s: arrangement %s has no size encoding in this class",
			in.Name, zn.Arr)
	}
	if err := in.zVector(zd, 3); err != nil {
		return nil, err
	}
	if zd.Arr != zn.Arr {
		return nil, fmt.Errorf("%s: operands 2 and 3 carry arrangements %s and %s, they must match",
			in.Name, zn.Arr, zd.Arr)
	}
	esize := zn.Arr.elemBits()
	v, err := in.shiftImmAmount(imm, 1, 0, esize-1)
	if err != nil {
		return nil, err
	}
	c := esize + v
	word := setShiftImmTsz16(in.Word, c)
	word = extSet(word, extFieldRn, uint32(zn.Reg))
	word = extSet(word, extFieldRd, uint32(zd.Reg))
	return extWordLE(word), nil
}

// encodeShiftImmXar fills the three-source extract and narrow: imm, Zm.T,
// Zdn.T, Zdn.T, the destination spelled twice and encoded once.  C = 2 x
// esize - amount over the shared element size.
func (in ExtInstr) encodeShiftImmXar(ops []ExtOperand) ([]byte, error) {
	imm, zm, zdn, zdn2 := ops[0], ops[1], ops[2], ops[3]
	if err := in.zVector(zm, 2); err != nil {
		return nil, err
	}
	if _, ok := zm.Arr.sizeBits(); !ok {
		return nil, fmt.Errorf("%s: arrangement %s has no size encoding in this class",
			in.Name, zm.Arr)
	}
	if err := in.zVector(zdn, 3); err != nil {
		return nil, err
	}
	if err := in.zVector(zdn2, 4); err != nil {
		return nil, err
	}
	if zdn2.Reg != zdn.Reg || zdn2.Arr != zdn.Arr {
		return nil, fmt.Errorf("%s: operands 3 and 4 are the same register Zdn, got Z%d and Z%d",
			in.Name, zdn.Reg, zdn2.Reg)
	}
	if zdn.Arr != zm.Arr {
		return nil, fmt.Errorf("%s: operands 2 and 3 carry arrangements %s and %s, they must match",
			in.Name, zm.Arr, zdn.Arr)
	}
	esize := zm.Arr.elemBits()
	v, err := in.shiftImmAmount(imm, 1, 1, esize-1)
	if err != nil {
		return nil, err
	}
	c := 2*esize - v
	word := setShiftImmTsz16(in.Word, c)
	word = extSet(word, extFieldRn, uint32(zm.Reg))
	word = extSet(word, extFieldRd, uint32(zdn.Reg))
	return extWordLE(word), nil
}

// encodeShiftImmNarrow fills the three-vector narrowing shift by immediate:
// imm, Zn.Tb, Zd.T, a right shift of the wide source whose result the
// destination one element step down keeps (.H+.B, .S+.H, .D+.S).  The
// amount runs 1..esize over the destination's element size and C = 2 x
// esize - amount, split imm3 into bits 18..16, the low tsz pair into bits
// 20..19 and the top tsz bit into bit 22.
func (in ExtInstr) encodeShiftImmNarrow(ops []ExtOperand) ([]byte, error) {
	imm, zn, zd := ops[0], ops[1], ops[2]
	if err := in.zVector(zn, 2); err != nil {
		return nil, err
	}
	if zn.Arr < ExtArrH || zn.Arr > ExtArrD {
		return nil, fmt.Errorf("%s: operand 2 carries arrangement %s, want .H, .S or .D", in.Name, zn.Arr)
	}
	if err := in.zVector(zd, 3); err != nil {
		return nil, err
	}
	if zd.Arr != zn.Arr-1 {
		return nil, fmt.Errorf("%s: operand 3 carries arrangement %s, want one element step below %s",
			in.Name, zd.Arr, zn.Arr)
	}
	esize := zd.Arr.elemBits()
	v, err := in.shiftImmAmount(imm, 1, 1, esize)
	if err != nil {
		return nil, err
	}
	c := 2*esize - v
	word := in.Word
	word = extSet(word, extFieldImm3T16, uint32(c))
	word = extSet(word, extFieldTszM19, uint32(c>>3))
	word = extSet(word, extFieldTszH22, uint32(c>>5))
	word = extSet(word, extFieldRn, uint32(zn.Reg))
	word = extSet(word, extFieldRd, uint32(zd.Reg))
	return extWordLE(word), nil
}

// encodeShiftImmNarrowDual fills the SVE2.1 dual-register narrowing shift by
// immediate: imm, [Zn1.Tb-Zn2.Tb], Zd.T.  The two-register list's first
// register rides the first-source slot, validated against the row's locked
// list arrangement, and the destination the destination slot, one element
// step below the list; the imm4 field at bits 19..16 carries esize - amount
// over the destination's own element size, the amount running 1..esize.
// The byte-destination rows, the SVE2.3 wave over a halfword list, hold
// the same esize - amount within reach of the three bits at 18..16, bit 19
// standing as the wave's class marker in the row's word.
func (in ExtInstr) encodeShiftImmNarrowDual(ops []ExtOperand) ([]byte, error) {
	imm, zn, zd := ops[0], ops[1], ops[2]
	// The dash list is this form's own spelling of its two sources, so the
	// plain-register guard runs without it and the length check below owns
	// the diagnostic.
	list := zn.List
	zn.List = 0
	if err := in.zVector(zn, 2); err != nil {
		return nil, err
	}
	zn.List = list
	if zn.List != 2 {
		return nil, fmt.Errorf("%s: operand 2 wants the two-register list [Zn1.%s-Zn2.%s], got %d register",
			in.Name, zn.Arr, zn.Arr, zn.List+1)
	}
	if zd.Kind != ExtZReg {
		return nil, fmt.Errorf("%s: operand 3 wants a scalable vector register, got %s",
			in.Name, zd.Kind)
	}
	if zd.Reg < 0 || zd.Reg > 31 {
		return nil, fmt.Errorf("%s: operand 3 is Z%d, outside Z0-Z31", in.Name, zd.Reg)
	}
	if zd.Arr != zn.Arr-1 {
		return nil, fmt.Errorf("%s: operand 3 carries arrangement %s, want one element step below %s",
			in.Name, zd.Arr, zn.Arr)
	}
	esize := zd.Arr.elemBits()
	v, err := in.shiftImmAmount(imm, 1, 1, esize)
	if err != nil {
		return nil, err
	}
	amount := uint32(esize - v)
	var word uint32
	if esize == 8 {
		// The byte-destination rows of the SVE2.3 wave carry the same
		// esize-minus-amount algebra in the three-bit SME_SHRIMM3 slot at
		// bits 18..16, the class marker at bit 19 riding the row's word.
		word = extSet(in.Word, extFieldImm3T16, amount)
	} else {
		word = extSet(in.Word, extFieldImm4T16, amount)
	}
	word = extSet(word, extFieldRn, uint32(zn.Reg))
	word = extSet(word, extFieldRd, uint32(zd.Reg))
	return extWordLE(word), nil
}

// encodeShiftImmWide fills the three-vector widening shift by immediate:
// imm, Zn.Tb, Zd.T, a left shift of the narrow source into a destination
// one element step up (.B+.H, .H+.S, .S+.D).  The amount runs
// 0..esize-1 over the source's element size and C = esize + amount, split
// like the narrowing class.
func (in ExtInstr) encodeShiftImmWide(ops []ExtOperand) ([]byte, error) {
	imm, zn, zd := ops[0], ops[1], ops[2]
	if err := in.zVector(zn, 2); err != nil {
		return nil, err
	}
	if zn.Arr < ExtArrB || zn.Arr > ExtArrS {
		return nil, fmt.Errorf("%s: operand 2 carries arrangement %s, want .B, .H or .S", in.Name, zn.Arr)
	}
	if err := in.zVector(zd, 3); err != nil {
		return nil, err
	}
	if zd.Arr != zn.Arr+1 {
		return nil, fmt.Errorf("%s: operand 3 carries arrangement %s, want one element step above %s",
			in.Name, zd.Arr, zn.Arr)
	}
	esize := zn.Arr.elemBits()
	v, err := in.shiftImmAmount(imm, 1, 0, esize-1)
	if err != nil {
		return nil, err
	}
	c := esize + v
	word := in.Word
	word = extSet(word, extFieldImm3T16, uint32(c))
	word = extSet(word, extFieldTszM19, uint32(c>>3))
	word = extSet(word, extFieldTszH22, uint32(c>>5))
	word = extSet(word, extFieldRn, uint32(zn.Reg))
	word = extSet(word, extFieldRd, uint32(zd.Reg))
	return extWordLE(word), nil
}

// encodeCountPnW fills the predicate-counter step with a scalar result:
// Rd, Pn.T, Rd, the destination spelled twice.  The predicate occupies the
// four-bit field at bits 8..5 and its arrangement feeds the size field.
func (in ExtInstr) encodeCountPnW(ops []ExtOperand) ([]byte, error) {
	rd, pn := ops[0], ops[1]
	if err := in.generalOperand(rd, 1, 1); err != nil {
		return nil, err
	}
	if err := in.predicateOperand(pn, 2, 0, 15, ExtArrNone); err != nil {
		return nil, err
	}
	if err := in.generalOperand(ops[2], 3, 1); err != nil {
		return nil, err
	}
	if ops[2].Reg != rd.Reg || ops[2].Reg31 != rd.Reg31 {
		return nil, fmt.Errorf("%s: operands 1 and 3 are the same register, got R%d and R%d",
			in.Name, rd.Reg, ops[2].Reg)
	}
	size, ok := pn.Arr.sizeBits()
	if !ok {
		return nil, fmt.Errorf("%s: arrangement %s has no size encoding in this class",
			in.Name, pn.Arr)
	}
	word := in.Word
	word = extSet(word, extFieldPn4, uint32(pn.Reg))
	word = extSet(word, extFieldRd, uint32(rd.Reg))
	word = extSet(word, in.Size, size)
	return extWordLE(word), nil
}

// simdReg validates a 128-bit SIMD register operand of the reduction
// classes: V0-V31, written bare, no suffix and no qualifier.
func (in ExtInstr) simdReg(op ExtOperand, position int) error {
	if op.Kind != ExtVReg {
		return fmt.Errorf("%s: operand %d wants a SIMD register, got %s",
			in.Name, position, op.Kind)
	}
	if op.Reg < 0 || op.Reg > 31 {
		return fmt.Errorf("%s: operand %d is V%d, outside V0-V31", in.Name, position, op.Reg)
	}
	if op.Arr != ExtArrNone || op.Qual != ExtQualNone {
		return fmt.Errorf("%s: operand %d takes no suffix, got %s%s",
			in.Name, position, op.Arr, op.Qual)
	}
	return nil
}

// encodeReduce fills the SVE reduction into a SIMD scalar: Zn.T, Pg (bare),
// Vd.  The governing predicate is the narrow three-bit field; the size bits
// ride the row's word where the class locks the arrangement, and follow the
// source's arrangement where it does not.
func (in ExtInstr) encodeReduce(ops []ExtOperand) ([]byte, error) {
	zn, pg, vd := ops[0], ops[1], ops[2]
	if err := in.zVector(zn, 1); err != nil {
		return nil, err
	}
	if err := in.barePredicate(pg, 2, 0, 7); err != nil {
		return nil, err
	}
	if err := in.simdReg(vd, 3); err != nil {
		return nil, err
	}
	size, err := in.zSize(zn.Arr)
	if err != nil {
		return nil, err
	}
	word := in.Word
	word = extSet(word, extFieldPgN, uint32(pg.Reg))
	word = extSet(word, extFieldRn, uint32(zn.Reg))
	word = extSet(word, extFieldRd, uint32(vd.Reg))
	if size != 0 {
		word = extSet(word, in.Size, size)
	}
	return extWordLE(word), nil
}

// encodeReduceReadBack fills the strict-accumulation reduction: Zn.T, Vd,
// Pg (bare), Vd, the SIMD destination spelled twice.
func (in ExtInstr) encodeReduceReadBack(ops []ExtOperand) ([]byte, error) {
	zn, vd, pg := ops[0], ops[1], ops[2]
	if err := in.zVector(zn, 1); err != nil {
		return nil, err
	}
	if err := in.simdReg(vd, 2); err != nil {
		return nil, err
	}
	if err := in.barePredicate(pg, 3, 0, 7); err != nil {
		return nil, err
	}
	if err := in.simdReg(ops[3], 4); err != nil {
		return nil, err
	}
	if ops[3].Reg != vd.Reg {
		return nil, fmt.Errorf("%s: operands 2 and 4 are the same register Vd, got V%d and V%d",
			in.Name, vd.Reg, ops[3].Reg)
	}
	size, err := in.zSize(zn.Arr)
	if err != nil {
		return nil, err
	}
	word := in.Word
	word = extSet(word, extFieldPgN, uint32(pg.Reg))
	word = extSet(word, extFieldRn, uint32(zn.Reg))
	word = extSet(word, extFieldRd, uint32(vd.Reg))
	if size != 0 {
		word = extSet(word, in.Size, size)
	}
	return extWordLE(word), nil
}

// sveMemFill validates one gather/scatter memory operand against the row's
// addressing mode and fills the register slots: the first parenthesised
// register or the scaled immediate goes to the second-source slot, the
// second parenthesis or the immediate-mode base to the first-source slot.
func (in ExtInstr) sveMemFill(word uint32, op ExtOperand, position int) (uint32, error) {
	if op.Kind != ExtSveMem {
		return 0, fmt.Errorf("%s: operand %d wants an SVE memory operand, got %s",
			in.Name, position, op.Kind)
	}
	switch in.SveMode {
	case ExtMemPair:
		// The VL-scaled marker has no register-pair spelling, so it refuses
		// here: without the refusal, the pair row would claim a (VL*0)
		// statement, whose fields it reads as the pair (R0), and lay down
		// its own word.
		if op.BaseVec || op.OffVec || op.Extend != 0 || op.Arr != ExtArrNone || op.Imm != 0 || op.VLScaled {
			return 0, fmt.Errorf("%s: operand %d wants two general registers, (Rn{<<%d})(Rm)",
				in.Name, position, in.SveShift)
		}
		if op.Shift != in.SveShift {
			return 0, fmt.Errorf("%s: operand %d wants the base scaled by <<%d, got <<%d",
				in.Name, position, in.SveShift, op.Shift)
		}
		// The pair base takes R0-R30 and the ZR spelling of the thirty-first
		// slot, never the RSP one: the live oracle's verdict on every row of
		// the family, the zero spelling riding the base whenever the offset
		// carries no thirty-first spelling of its own.
		base := op.Reg
		switch {
		case op.Reg31 == 1 && op.Off != 31:
			base = 31
		case op.Reg31 == 2 && op.Off != 31 || op.Reg31 > 2:
			return 0, fmt.Errorf("%s: operand %d's base is outside R0-R30, with ZR allowed", in.Name, position)
		case op.Reg31 == 0 && (base < 0 || base > 30):
			return 0, fmt.Errorf("%s: operand %d's base is R%d, outside R0-R30", in.Name, position, base)
		}
		word = extSet(word, extFieldRm, uint32(base))
		word, err := in.sveMemOff(word, op, position)
		if err != nil {
			return 0, err
		}
		return word, nil
	case ExtMemVecOff, ExtMemExt32:
		if !op.BaseVec {
			return 0, fmt.Errorf("%s: operand %d wants a vector base, (Zn.%s{<<%d})(Rm)",
				in.Name, position, in.SveBase, in.SveShift)
		}
		if op.Arr != in.SveBase {
			return 0, fmt.Errorf("%s: operand %d's base carries arrangement %s, want %s",
				in.Name, position, op.Arr, in.SveBase)
		}
		if in.SveMode == ExtMemExt32 && op.Extend != 1 {
			return 0, fmt.Errorf("%s: operand %d wants the UXTW extension on the base", in.Name, position)
		}
		if in.SveMode == ExtMemVecOff && op.Extend != 0 {
			return 0, fmt.Errorf("%s: operand %d takes no extension on the base", in.Name, position)
		}
		if op.Shift != in.SveShift {
			return 0, fmt.Errorf("%s: operand %d wants the base scaled by <<%d, got <<%d",
				in.Name, position, in.SveShift, op.Shift)
		}
		if op.Reg < 0 || op.Reg > 31 {
			return 0, fmt.Errorf("%s: operand %d's base is Z%d, outside Z0-Z31", in.Name, position, op.Reg)
		}
		word = extSet(word, extFieldRm, uint32(op.Reg))
		word, err := in.sveMemOff(word, op, position)
		if err != nil {
			return 0, err
		}
		return word, nil
	case ExtMemImm:
		if !op.BaseVec || op.Extend != 0 || op.Shift != 0 || op.Off != -1 {
			return 0, fmt.Errorf("%s: operand %d wants an immediate offset on a vector base, imm(Zn.%s)",
				in.Name, position, in.SveBase)
		}
		if op.Arr != in.SveBase {
			return 0, fmt.Errorf("%s: operand %d's base carries arrangement %s, want %s",
				in.Name, position, op.Arr, in.SveBase)
		}
		if op.Reg < 0 || op.Reg > 31 {
			return 0, fmt.Errorf("%s: operand %d's base is Z%d, outside Z0-Z31", in.Name, position, op.Reg)
		}
		esize := int64(1) << uint(in.SveShift)
		if op.Imm < 0 || op.Imm%esize != 0 || op.Imm/esize > 31 {
			return 0, fmt.Errorf("%s: operand %d's displacement %d is not a multiple of %d up to %d",
				in.Name, position, op.Imm, esize, 31*esize)
		}
		word = extSet(word, extFieldRm, uint32(op.Imm/esize))
		word = extSet(word, extFieldRn, uint32(op.Reg))
		return word, nil
	case ExtMemVecBase:
		if !op.BaseVec || op.Extend != 0 || op.Shift != 0 || op.Off != -1 {
			return 0, fmt.Errorf("%s: operand %d wants the vector base alone, (Zn.%s)",
				in.Name, position, in.SveBase)
		}
		if op.Arr != in.SveBase {
			return 0, fmt.Errorf("%s: operand %d's base carries arrangement %s, want %s",
				in.Name, position, op.Arr, in.SveBase)
		}
		if op.Reg < 0 || op.Reg > 31 {
			return 0, fmt.Errorf("%s: operand %d's base is Z%d, outside Z0-Z31", in.Name, position, op.Reg)
		}
		return extSet(word, extFieldRn, uint32(op.Reg)), nil
	case ExtMemGenVecOff:
		// (Rm)(Zn.T): the general offset fills the second-source slot, the
		// vector base the first-source slot, unshifted.
		if op.BaseVec || op.Extend != 0 || op.Shift != 0 || op.Arr != ExtArrNone || op.Imm != 0 {
			return 0, fmt.Errorf("%s: operand %d wants a general offset on a vector base, (Rm)(Zn.%s)",
				in.Name, position, in.SveBase)
		}
		if !op.OffVec || op.OffArr != in.SveBase {
			return 0, fmt.Errorf("%s: operand %d's base carries arrangement %s, want %s",
				in.Name, position, offArrName(op), in.SveBase)
		}
		// The general offset takes R0-R30 and both of the thirty-first
		// slot's spellings, RSP and ZR, which lay down the identical word:
		// the live oracle's verdict on the gather and the scatter of the
		// family and on the non-temporal rows beside them.  A plain R31 is
		// no register at all, the token-level refusal the layer mirrors on
		// the operand.
		offset := op.Reg
		if op.Reg31 == 0 && (offset < 0 || offset > 30) || op.Reg31 > 2 {
			return 0, fmt.Errorf("%s: operand %d's offset is outside R0-R30, with ZR or RSP allowed", in.Name, position)
		}
		if op.Reg31 != 0 {
			offset = 31
		}
		if op.Off < 0 || op.Off > 31 {
			return 0, fmt.Errorf("%s: operand %d's base is Z%d, outside Z0-Z31", in.Name, position, op.Off)
		}
		word = extSet(word, extFieldRm, uint32(offset))
		return extSet(word, extFieldRn, uint32(op.Off)), nil
	case ExtMemScalImm:
		// imm(Rn|SP), the imm5 offset scaled by the access size; the bare
		// (Rn|SP) carries imm 0.
		if op.BaseVec || op.OffVec || op.Extend != 0 || op.Shift != 0 || op.Imm < 0 {
			return 0, fmt.Errorf("%s: operand %d wants a scalar base with an immediate, imm(Rn|SP)",
				in.Name, position)
		}
		if op.Off != -1 {
			return 0, fmt.Errorf("%s: operand %d wants one register in the memory operand", in.Name, position)
		}
		base := op.Reg
		if op.Reg31 == 0 && (base < 0 || base > 30) || op.Reg31 > 2 {
			return 0, fmt.Errorf("%s: operand %d's base is outside R0-R30, with ZR or RSP allowed", in.Name, position)
		}
		if op.Reg31 != 0 {
			base = 31
		}
		esize := int64(1) << uint(in.SveShift)
		if op.Imm%esize != 0 || op.Imm/esize > 31 {
			return 0, fmt.Errorf("%s: operand %d's displacement %d is not a multiple of %d up to %d",
				in.Name, position, op.Imm, esize, 31*esize)
		}
		word = extSet(word, extFieldRm, uint32(op.Imm/esize))
		return extSet(word, extFieldRn, uint32(base)), nil
	case ExtMemScalImm4:
		// simm4(Rn|SP), a signed imm4 at 19..16 scaled by the access size,
		// bit 20 fixed zero; the bare (Rn|SP) carries imm 0.
		if op.BaseVec || op.OffVec || op.Extend != 0 || op.Shift != 0 || op.Off != -1 {
			return 0, fmt.Errorf("%s: operand %d wants a scalar base with an immediate, simm4(Rn|SP)",
				in.Name, position)
		}
		base := op.Reg
		if op.Reg31 == 0 && (base < 0 || base > 30) || op.Reg31 > 2 {
			return 0, fmt.Errorf("%s: operand %d's base is outside R0-R30, with ZR or RSP allowed", in.Name, position)
		}
		if op.Reg31 != 0 {
			base = 31
		}
		esize := int64(1) << uint(in.SveShift)
		mult := op.Imm / esize
		if op.Imm%esize != 0 || mult < -8 || mult > 7 {
			return 0, fmt.Errorf("%s: operand %d's displacement %d is not a multiple of %d from %d to %d",
				in.Name, position, op.Imm, esize, -8*esize, 7*esize)
		}
		word = extSet(word, extFieldImm4, uint32(mult)&0xF)
		return extSet(word, extFieldRn, uint32(base)), nil
	case ExtMemScalImm6:
		// imm(Rn|SP), the unsigned imm6 at 21..16 scaled by the access
		// size; the bare (Rn|SP) carries imm 0.
		if op.BaseVec || op.OffVec || op.Extend != 0 || op.Shift != 0 || op.Imm < 0 {
			return 0, fmt.Errorf("%s: operand %d wants a scalar base with an immediate, imm(Rn|SP)",
				in.Name, position)
		}
		if op.Off != -1 {
			return 0, fmt.Errorf("%s: operand %d wants one register in the memory operand", in.Name, position)
		}
		base := op.Reg
		if op.Reg31 == 0 && (base < 0 || base > 30) || op.Reg31 > 2 {
			return 0, fmt.Errorf("%s: operand %d's base is outside R0-R30, with ZR or RSP allowed", in.Name, position)
		}
		if op.Reg31 != 0 {
			base = 31
		}
		esize := int64(1) << uint(in.SveShift)
		if op.Imm%esize != 0 || op.Imm/esize > 63 {
			return 0, fmt.Errorf("%s: operand %d's displacement %d is not a multiple of %d up to %d",
				in.Name, position, op.Imm, esize, 63*esize)
		}
		word = extSet(word, extFieldImm6Rm, uint32(op.Imm/esize))
		return extSet(word, extFieldRn, uint32(base)), nil
	case ExtMemScalVL6:
		// (±VL*n)(Rn|SP): the signed imm6 at 21..16 counts whole vector
		// lengths, -32 to 31, the toolchain's encodeImm61622V5.
		if op.BaseVec || op.OffVec || op.Extend != 0 || op.Shift != 0 || op.Reg != 0 || op.Arr != ExtArrNone {
			return 0, fmt.Errorf("%s: operand %d wants a scalar base with a VL-scaled immediate, (±VL*n)(Rn|SP)",
				in.Name, position)
		}
		if op.Off < 0 {
			return 0, fmt.Errorf("%s: operand %d wants the base register in the memory operand", in.Name, position)
		}
		base := op.Off
		if op.Reg31 == 0 && (op.Off < 0 || op.Off > 30) || op.Reg31 > 2 {
			return 0, fmt.Errorf("%s: operand %d's base is outside R0-R30, with ZR or RSP allowed", in.Name, position)
		}
		if op.Reg31 != 0 {
			base = 31
		}
		if op.Imm < -32 || op.Imm > 31 {
			return 0, fmt.Errorf("%s: operand %d's VL multiplier %d is outside the range -32..31",
				in.Name, position, op.Imm)
		}
		word = extSet(word, extFieldImm6Rm, uint32(op.Imm)&0x3F)
		return extSet(word, extFieldRn, uint32(base)), nil
	case ExtMemScalVL, ExtMemScalVLMulti, ExtMemScalVLStruct:
		// (±VL*n)(Rn|SP): the imm4 multiplier rides the low nibble of the
		// second-source slot; the multi-vector rows scale it by the list
		// length their SveShift names first, and the multiple-structure rows
		// by the register count their mnemonic names, the imm4 counting
		// whole structures where the spelling counts vector lengths.
		if op.BaseVec || op.OffVec || op.Extend != 0 || op.Shift != 0 || op.Reg != 0 || op.Arr != ExtArrNone {
			return 0, fmt.Errorf("%s: operand %d wants a scalar base with a VL-scaled immediate, (±VL*n)(Rn|SP)",
				in.Name, position)
		}
		if op.Off < 0 {
			return 0, fmt.Errorf("%s: operand %d wants the base register in the memory operand", in.Name, position)
		}
		base := op.Off
		if op.Reg31 == 0 && (op.Off < 0 || op.Off > 30) || op.Reg31 > 2 {
			return 0, fmt.Errorf("%s: operand %d's base is outside R0-R30, with ZR or RSP allowed", in.Name, position)
		}
		if op.Reg31 != 0 {
			base = 31
		}
		mult := op.Imm
		if in.SveMode == ExtMemScalVLMulti {
			len := int64(1) << uint(in.SveShift)
			if mult%len != 0 {
				return 0, fmt.Errorf("%s: operand %d's multiplier %d is not a multiple of %d",
					in.Name, position, mult, len)
			}
			mult /= len
		}
		if in.SveMode == ExtMemScalVLStruct {
			count := int64(extMnemonicListCount(in.Name))
			if mult%count != 0 {
				return 0, fmt.Errorf("%s: operand %d's multiplier %d is not a multiple of %d, the structure's register count",
					in.Name, position, mult, count)
			}
			mult /= count
		}
		if mult < -8 || mult > 7 {
			return 0, fmt.Errorf("%s: operand %d's VL multiplier %d is outside the range -8..7",
				in.Name, position, mult)
		}
		word = extSet(word, extFieldImm4, uint32(mult)&0xF)
		return extSet(word, extFieldRn, uint32(base)), nil
	case ExtMemVecModOff:
		// (Zn.T.mod{<<s})(Rm|SP): the modified vector offset fills the
		// second-source slot, SXTW setting bit 22 over the UXTW word, the
		// general base the first-source slot, whose thirty-first register
		// spells the stack pointer alone.
		if !op.BaseVec || op.OffVec || op.Arr != in.SveBase {
			return 0, fmt.Errorf("%s: operand %d wants a %s offset on a general base, (Zn.%s.UXTW{<<%d})(Rm)",
				in.Name, position, in.SveBase, in.SveBase, in.SveShift)
		}
		if op.Extend == 0 {
			return 0, fmt.Errorf("%s: operand %d wants the UXTW or SXTW extension on the offset",
				in.Name, position)
		}
		if op.Shift != in.SveShift {
			return 0, fmt.Errorf("%s: operand %d wants the offset scaled by <<%d, got <<%d",
				in.Name, position, in.SveShift, op.Shift)
		}
		if op.Reg < 0 || op.Reg > 31 {
			return 0, fmt.Errorf("%s: operand %d's offset is Z%d, outside Z0-Z31", in.Name, position, op.Reg)
		}
		base := op.Off
		if op.Reg31 == 0 && (op.Off < 0 || op.Off > 30) {
			return 0, fmt.Errorf("%s: operand %d's base is outside R0-R30, with RSP allowed", in.Name, position)
		}
		if op.Reg31 != 0 && op.Reg31 != 2 {
			return 0, fmt.Errorf("%s: operand %d's base is outside R0-R30, with RSP allowed", in.Name, position)
		}
		if op.Reg31 == 2 {
			base = 31
		}
		word = extSet(word, extFieldRm, uint32(op.Reg))
		word = extSet(word, extFieldRn, uint32(base))
		if op.Extend == 2 {
			word |= 1 << 22
		}
		return word, nil
	default:
		return 0, fmt.Errorf("%s: the row names no addressing mode", in.Name)
	}
}

// offArrName renders the element size of a memory operand's second
// parenthesis for diagnostics, the empty string when it spells no vector.
func offArrName(op ExtOperand) string {
	if !op.OffVec {
		return ""
	}
	return op.OffArr.String()
}

// sveMemOff validates the offset register of the parenthesised memory modes
// and fills the first-source slot: a plain R0-R30, or the stack-pointer
// spelling of the thirty-first slot.  A Reg31 of one on a register-pair
// operand names the base's ZR spelling, whose slot takes the zero register
// alone, so the offset reads plain whenever the zero spelling sits on the
// base and the offset carries no thirty-first spelling of its own.
func (in ExtInstr) sveMemOff(word uint32, op ExtOperand, position int) (uint32, error) {
	if op.Off < 0 {
		return 0, fmt.Errorf("%s: operand %d wants a second register in the memory operand",
			in.Name, position)
	}
	if op.Reg31 == 2 && op.Off == 31 {
		return extSet(word, extFieldRn, 31), nil
	}
	if op.Reg31 == 1 && op.Off != 31 {
		return extSet(word, extFieldRn, uint32(op.Off)), nil
	}
	if op.Reg31 != 0 || op.Off < 0 || op.Off > 30 {
		return 0, fmt.Errorf("%s: operand %d's offset register is outside R0-R30, with RSP allowed",
			in.Name, position)
	}
	return extSet(word, extFieldRn, uint32(op.Off)), nil
}

// svePredicate validates the governing predicate of a gather or scatter: the
// narrow three-bit field, no arrangement suffix, zeroing on the loads and
// bare on the stores.
func (in ExtInstr) svePredicate(op ExtOperand, position int, zeroing bool) (uint32, error) {
	if err := in.predicateOperand(op, position, 0, 7, ExtArrNone); err != nil {
		return 0, err
	}
	if op.Arr != ExtArrNone {
		return 0, fmt.Errorf("%s: operand %d carries no arrangement suffix, got %s",
			in.Name, position, op.Arr)
	}
	if zeroing && op.Qual != ExtQualZeroing {
		return 0, fmt.Errorf("%s: operand %d wants the zeroing qualifier, got %q",
			in.Name, position, op.Qual)
	}
	if !zeroing && op.Qual != ExtQualNone {
		return 0, fmt.Errorf("%s: operand %d takes no qualifier, got %q",
			in.Name, position, op.Qual)
	}
	return uint32(op.Reg), nil
}

// sveList validates the destination or source vector of a gather or scatter
// against the row's locked list arrangement.  The multiple-structure loads
// and stores name their list length in the mnemonic's own digit, and the
// operand's list must match it; the range lists of the multi-vector forms
// never reach here, their rows validate them themselves.
func (in ExtInstr) sveList(op ExtOperand, position int) (uint32, error) {
	if op.Kind != ExtZReg {
		return 0, fmt.Errorf("%s: operand %d wants a scalable vector register, got %s",
			in.Name, position, op.Kind)
	}
	if op.Reg < 0 || op.Reg > 31 {
		return 0, fmt.Errorf("%s: operand %d is Z%d, outside Z0-Z31", in.Name, position, op.Reg)
	}
	if want := extMnemonicListCount(in.Name); (want > 1) != (op.List > 1) || op.List > want {
		return 0, fmt.Errorf("%s: operand %d carries a %d register list, want %d",
			in.Name, position, op.List, want)
	}
	if op.Arr != in.Arr {
		return 0, fmt.Errorf("%s: operand %d carries arrangement %s, want %s",
			in.Name, position, op.Arr, in.Arr)
	}
	return uint32(op.Reg), nil
}

// extMnemonicListCount reads the list length a load or store mnemonic
// names, the digit straight after its ZLD or ZST prefix; one where the
// mnemonic carries no digit.
func extMnemonicListCount(mnem string) int {
	rest, ok := strings.CutPrefix(mnem, "ZLD")
	if !ok {
		rest, ok = strings.CutPrefix(mnem, "ZST")
	}
	if !ok || rest == "" {
		return 1
	}
	if c := rest[0]; c >= '2' && c <= '4' {
		return int(c - '0')
	}
	return 1
}

// encodeSveLoad fills the gather load: mem, Pg/Z, Zt.T.  The addressing mode
// is the row's own, its fixed word carrying the mode and list-size bits, and
// the operands fill the register slots the mode names.
func (in ExtInstr) encodeSveLoad(ops []ExtOperand) ([]byte, error) {
	word, err := in.sveMemFill(in.Word, ops[0], 1)
	if err != nil {
		return nil, err
	}
	pg, err := in.svePredicate(ops[1], 2, true)
	if err != nil {
		return nil, err
	}
	zt, err := in.sveList(ops[2], 3)
	if err != nil {
		return nil, err
	}
	word = extSet(word, extFieldPgN, pg)
	word = extSet(word, extFieldRd, zt)
	return extWordLE(word), nil
}

// encodeSveStore fills the scatter store: Zt.T, Pg, mem, mirroring the load
// with the list first and a bare governing predicate.
func (in ExtInstr) encodeSveStore(ops []ExtOperand) ([]byte, error) {
	zt, err := in.sveList(ops[0], 1)
	if err != nil {
		return nil, err
	}
	pg, err := in.svePredicate(ops[1], 2, false)
	if err != nil {
		return nil, err
	}
	word, err := in.sveMemFill(in.Word, ops[2], 3)
	if err != nil {
		return nil, err
	}
	word = extSet(word, extFieldPgN, pg)
	word = extSet(word, extFieldRd, zt)
	return extWordLE(word), nil
}

// sveMultiPredicate validates the governing predicate-as-counter of the
// multi-vector loads and stores: PN8-PN15, bare of arrangement, zeroing on
// the loads and bare on the stores.
func (in ExtInstr) sveMultiPredicate(op ExtOperand, position int, zeroing bool) (uint32, error) {
	if op.Kind != ExtPNReg {
		return 0, fmt.Errorf("%s: operand %d wants a predicate-as-counter register, got %s",
			in.Name, position, op.Kind)
	}
	if op.Reg < 8 || op.Reg > 15 {
		return 0, fmt.Errorf("%s: operand %d is PN%d, outside PN8-PN15", in.Name, position, op.Reg)
	}
	if op.Arr != ExtArrNone {
		return 0, fmt.Errorf("%s: operand %d carries arrangement %s, want none",
			in.Name, position, op.Arr)
	}
	if zeroing && op.Qual != ExtQualZeroing {
		return 0, fmt.Errorf("%s: operand %d wants the zeroing qualifier, got %q",
			in.Name, position, op.Qual)
	}
	if !zeroing && op.Qual != ExtQualNone {
		return 0, fmt.Errorf("%s: operand %d takes no qualifier, got %q",
			in.Name, position, op.Qual)
	}
	return uint32(op.Reg - 8), nil
}

// sveMultiList validates the range list of the multi-vector loads and stores
// and returns its first register and count: the row's own template names the
// length it encodes (bit 15 separates the four-register words from the
// two-register ones), and the list must name exactly that many consecutive
// registers under the row's locked arrangement, first aligned to the count.
func (in ExtInstr) sveMultiList(op ExtOperand, position int) (int, int, error) {
	want := 2
	if in.Word&0x8000 != 0 {
		want = 4
	}
	if op.Kind != ExtZReg {
		return 0, 0, fmt.Errorf("%s: operand %d wants a scalable vector register, got %s",
			in.Name, position, op.Kind)
	}
	if op.List != want {
		return 0, 0, fmt.Errorf("%s: operand %d wants a %d register range list, got %d registers",
			in.Name, position, want, op.List)
	}
	if op.Reg < 0 || op.Reg > 31 {
		return 0, 0, fmt.Errorf("%s: operand %d is Z%d, outside Z0-Z31", in.Name, position, op.Reg)
	}
	if op.Reg%want != 0 {
		return 0, 0, fmt.Errorf("%s: operand %d's list starts at Z%d, not aligned to %d",
			in.Name, position, op.Reg, want)
	}
	if op.Arr != in.Arr {
		return 0, 0, fmt.Errorf("%s: operand %d carries arrangement %s, want %s",
			in.Name, position, op.Arr, in.Arr)
	}
	return op.Reg, want, nil
}

// sveMultiZt fills the Zt field of a multi-vector row: the two-register
// lists divide the first register by two into bits 4..1, the four-register
// lists by four into bits 4..2.
func sveMultiZt(word uint32, first, count int) uint32 {
	if count == 4 {
		return extSet(word, ExtField{2, 3}, uint32(first/4))
	}
	return extSet(word, ExtField{1, 4}, uint32(first/2))
}

// encodeSveLoadMulti fills the multi-vector gather load: mem, PN/Z, the
// range list.
func (in ExtInstr) encodeSveLoadMulti(ops []ExtOperand) ([]byte, error) {
	word, err := in.sveMemFill(in.Word, ops[0], 1)
	if err != nil {
		return nil, err
	}
	pn, err := in.sveMultiPredicate(ops[1], 2, true)
	if err != nil {
		return nil, err
	}
	first, count, err := in.sveMultiList(ops[2], 3)
	if err != nil {
		return nil, err
	}
	word = extSet(word, extFieldPgN, pn)
	word = sveMultiZt(word, first, count)
	return extWordLE(word), nil
}

// encodeSveStoreMulti fills the multi-vector scatter store: the range list,
// PN, mem, mirroring the load with the list first and a bare predicate.
func (in ExtInstr) encodeSveStoreMulti(ops []ExtOperand) ([]byte, error) {
	first, count, err := in.sveMultiList(ops[0], 1)
	if err != nil {
		return nil, err
	}
	pn, err := in.sveMultiPredicate(ops[1], 2, false)
	if err != nil {
		return nil, err
	}
	word, err := in.sveMemFill(in.Word, ops[2], 3)
	if err != nil {
		return nil, err
	}
	word = extSet(word, extFieldPgN, pn)
	word = sveMultiZt(word, first, count)
	return extWordLE(word), nil
}

// encodeSvePrefetch fills the SVE prefetch: mem, Pg (bare), prfop.  The
// memory operand rides the row's own addressing mode, the governing
// predicate the narrow bare field, the operation the four-bit prfop field.
func (in ExtInstr) encodeSvePrefetch(ops []ExtOperand) ([]byte, error) {
	word, err := in.sveMemFill(in.Word, ops[0], 1)
	if err != nil {
		return nil, err
	}
	if err := in.predicateOperand(ops[1], 2, 0, 7, ExtArrNone); err != nil {
		return nil, err
	}
	if ops[1].Qual != ExtQualNone {
		return nil, fmt.Errorf("%s: operand 2 takes no qualifier, got %q", in.Name, ops[1].Qual)
	}
	if ops[2].Kind != ExtImm {
		return nil, fmt.Errorf("%s: operand 3 wants a prefetch operation, got %s", in.Name, ops[2].Kind)
	}
	if ops[2].Imm < 0 || ops[2].Imm > 13 || ops[2].Imm == 6 || ops[2].Imm == 7 {
		return nil, fmt.Errorf("%s: operand 3's prefetch operation %d is outside the named set",
			in.Name, ops[2].Imm)
	}
	word = extSet(word, extFieldPgN, uint32(ops[1].Reg))
	word = extSet(word, extFieldPrfop, uint32(ops[2].Imm))
	return extWordLE(word), nil
}

// encodeZCopyScalar fills the SVE2.1 scalar copy: scalar, Pg/M, Zd.T.  The
// scalar fills the first-source slot whatever its class: a general register
// (the thirty-first slot in its stack-pointer spelling) or a SIMD register.
func (in ExtInstr) encodeZCopyScalar(ops []ExtOperand) ([]byte, error) {
	src, pg, zd := ops[0], ops[1], ops[2]
	if src.Kind != ExtGReg && src.Kind != ExtVReg {
		return nil, fmt.Errorf("%s: operand 1 wants a general or SIMD register, got %s",
			in.Name, src.Kind)
	}
	reg := src.Reg
	if src.Kind == ExtGReg {
		if src.Reg31 == 1 {
			return nil, fmt.Errorf("%s: operand 1 wants a register or RSP, not ZR", in.Name)
		}
		if src.Reg31 == 2 {
			reg = 31
		}
	} else if src.Reg31 != 0 {
		return nil, fmt.Errorf("%s: operand 1 is V%d, outside V0-V31", in.Name, src.Reg)
	}
	if reg < 0 || reg > 31 {
		return nil, fmt.Errorf("%s: operand 1 is register %d, outside the 0-31 range", in.Name, reg)
	}
	if err := in.predicateOperand(pg, 2, 0, 7, ExtArrNone); err != nil {
		return nil, err
	}
	if pg.Qual != ExtQualMerging {
		return nil, fmt.Errorf("%s: operand 2 wants the merging qualifier, got %q", in.Name, pg.Qual)
	}
	if err := in.zVector(zd, 3); err != nil {
		return nil, err
	}
	if in.Arr != ExtArrNone && zd.Arr != in.Arr {
		return nil, fmt.Errorf("%s: operand 3 carries arrangement %s, want %s",
			in.Name, zd.Arr, in.Arr)
	}
	size, ok := zd.Arr.sizeBits()
	if !ok {
		return nil, fmt.Errorf("%s: arrangement %s has no size encoding in this class", in.Name, zd.Arr)
	}
	word := in.Word
	word = extSet(word, extFieldRn, uint32(reg))
	word = extSet(word, extFieldPgN, uint32(pg.Reg))
	word = extSet(word, extFieldRd, uint32(zd.Reg))
	word = extSet(word, extSizeBHSD, size)
	return extWordLE(word), nil
}

// signedImm8 resolves the signed imm8 operand of the SVE2.1 copy classes
// into its eight bits and shift flag: a spelled shift is validated as
// written, a bare multiple of 256 whose quotient stays in range derives one.
func (in ExtInstr) signedImm8(op ExtOperand) (imm8, sh int, err error) {
	if op.Kind != ExtImm {
		return 0, 0, fmt.Errorf("%s: operand 1 wants an immediate, got %s", in.Name, op.Kind)
	}
	switch {
	case op.HasShift:
		if op.Shift != 0 && op.Shift != 8 {
			return 0, 0, fmt.Errorf("%s: the shift amount must be 0 or 8, got %d", in.Name, op.Shift)
		}
		if op.Imm < -128 || op.Imm > 127 {
			return 0, 0, fmt.Errorf("%s: immediate %d is outside the signed 8-bit range -128..127",
				in.Name, op.Imm)
		}
		return int(op.Imm), op.Shift, nil
	case op.Imm >= -128 && op.Imm <= 127:
		return int(op.Imm), 0, nil
	case op.Imm%256 == 0 && op.Imm/256 >= -128 && op.Imm/256 <= 127 && op.Imm != 0:
		return int(op.Imm / 256), 8, nil
	default:
		return 0, 0, fmt.Errorf("%s: immediate %d is not a signed imm8, nor a multiple of 256 the shift bit can carry",
			in.Name, op.Imm)
	}
}

// encodeZCopyImm fills the SVE2.1 immediate copy: imm{, LSL #8}, Pg, Zd.T.
// The governing predicate is the wide four-bit field and the row names the
// qualifier it takes.
func (in ExtInstr) encodeZCopyImm(ops []ExtOperand) ([]byte, error) {
	imm, pg, zd := ops[0], ops[1], ops[2]
	imm8, sh, err := in.signedImm8(imm)
	if err != nil {
		return nil, err
	}
	if err := in.predicateOperand(pg, 2, 0, 15, ExtArrNone); err != nil {
		return nil, err
	}
	if pg.Qual != in.PgQual {
		return nil, fmt.Errorf("%s: operand 2 wants the %s qualifier, got %q",
			in.Name, in.PgQual, pg.Qual)
	}
	if err := in.zVector(zd, 3); err != nil {
		return nil, err
	}
	size, ok := zd.Arr.sizeBits()
	if !ok {
		return nil, fmt.Errorf("%s: arrangement %s has no size encoding in this class", in.Name, zd.Arr)
	}
	word := in.Word
	word = extSet(word, extFieldImm8, uint32(imm8))
	if sh != 0 {
		word = extSet(word, extFieldSh, 1)
	}
	word = extSet(word, ExtField{16, 4}, uint32(pg.Reg))
	word = extSet(word, extFieldRd, uint32(zd.Reg))
	word = extSet(word, extSizeBHSD, size)
	return extWordLE(word), nil
}

// extDupIndexRange names the index range of the indexed duplication per class
// and arrangement: the SVE2.1 ZDUP class's lane counts the elements of 512
// bits (the toolchain's encodeImm2Tsz), the SME2 ZDUPQ class's the elements
// of 128 bits (encodeI1Tsz).
func extDupIndexRange(name string, arr ExtArrangement) (max int, ok bool) {
	if name == "ZDUPQ" {
		switch arr {
		case ExtArrB:
			return 15, true
		case ExtArrH:
			return 7, true
		case ExtArrS:
			return 3, true
		}
		return 0, false
	}
	switch arr {
	case ExtArrB:
		return 63, true
	case ExtArrH:
		return 31, true
	case ExtArrS:
		return 15, true
	case ExtArrD:
		return 7, true
	case ExtArrQ:
		return 3, true
	default:
		return 0, false
	}
}

// encodeZDupIndexed fills the SVE2.1 indexed duplication: Zn.T[idx], Zd.T.
// The row's template carries the size one-hot and the constant bit 13;
// SveShift names the first index bit inside the tsz window, whose top two
// bits (the whole index for .Q) delegate to the imm2 field at 23..22, the
// SME2 quadword duplication riding the window alone.
func (in ExtInstr) encodeZDupIndexed(ops []ExtOperand) ([]byte, error) {
	zn, zd := ops[0], ops[1]
	for i, op := range []ExtOperand{zn, zd} {
		if op.Kind != ExtZReg {
			return nil, fmt.Errorf("%s: operand %d wants a scalable vector register, got %s",
				in.Name, i+1, op.Kind)
		}
		if op.Reg < 0 || op.Reg > 31 {
			return nil, fmt.Errorf("%s: operand %d is Z%d, outside Z0-Z31", in.Name, i+1, op.Reg)
		}
		if op.List != 0 {
			return nil, fmt.Errorf("%s: operand %d carries a list, which this form does not take",
				in.Name, i+1)
		}
		if op.Arr == ExtArrNone {
			return nil, fmt.Errorf("%s: operand %d carries no arrangement suffix", in.Name, i+1)
		}
	}
	if in.Arr != ExtArrNone && zn.Arr != in.Arr {
		return nil, fmt.Errorf("%s: operand 1 carries arrangement %s, want %s",
			in.Name, zn.Arr, in.Arr)
	}
	if !zn.HasLane {
		return nil, fmt.Errorf("%s: operand 1 wants an element index, Zn.T[idx]", in.Name)
	}
	if zd.HasLane {
		return nil, fmt.Errorf("%s: operand 2 takes no lane index", in.Name)
	}
	if zn.Arr != zd.Arr {
		return nil, fmt.Errorf("%s: operands 1 and 2 carry arrangements %s and %s, they must match",
			in.Name, zn.Arr, zd.Arr)
	}
	max, ok := extDupIndexRange(in.Name, zn.Arr)
	if !ok {
		return nil, fmt.Errorf("%s: arrangement %s carries no indexed form", in.Name, zn.Arr)
	}
	if zn.Lane < 0 || zn.Lane > max {
		return nil, fmt.Errorf("%s: the element index %d is outside the range 0..%d",
			in.Name, zn.Lane, max)
	}
	laneBits := 21 - in.SveShift
	var idx uint32
	if in.Name == "ZDUPQ" {
		idx = uint32(zn.Lane) << uint(in.SveShift)
	} else {
		idx = uint32(zn.Lane&(1<<laneBits-1))<<uint(in.SveShift) |
			uint32(zn.Lane>>laneBits)<<22
	}
	word := in.Word
	word = extSet(word, extFieldRn, uint32(zn.Reg))
	word = extSet(word, extFieldRd, uint32(zd.Reg))
	word |= idx
	return extWordLE(word), nil
}

// encodeZDupImm fills the SVE2.1 immediate duplication: imm{, LSL #8},
// Zd.T, the arrangement feeding the size field.
func (in ExtInstr) encodeZDupImm(ops []ExtOperand) ([]byte, error) {
	imm, zd := ops[0], ops[1]
	imm8, sh, err := in.signedImm8(imm)
	if err != nil {
		return nil, err
	}
	if err := in.zVector(zd, 2); err != nil {
		return nil, err
	}
	size, ok := zd.Arr.sizeBits()
	if !ok {
		return nil, fmt.Errorf("%s: arrangement %s has no size encoding in this class", in.Name, zd.Arr)
	}
	word := in.Word
	word = extSet(word, extFieldImm8, uint32(imm8))
	if sh != 0 {
		word = extSet(word, extFieldSh, 1)
	}
	word = extSet(word, extFieldRd, uint32(zd.Reg))
	word = extSet(word, extSizeBHSD, size)
	return extWordLE(word), nil
}

// extLogicalImm encodes v as the AArch64 logical (bitmask) immediate over
// an element of width bits: it returns the thirteen N:immr:imms bits.  The
// algorithm mirrors asm's a64LogicalImm, itself a mirror of the toolchain's
// encodeLogicalImmArrEncoding; the layers are separate packages and the
// routine stays private on each side.
func extLogicalImm(v int64, width int) (uint32, bool) {
	u := uint64(v)
	if width < 64 {
		mask := uint64(1)<<uint(width) - 1
		u &= mask
		if u == 0 || u == mask {
			return 0, false
		}
	} else if u == 0 || u == ^uint64(0) {
		return 0, false
	}
	size := uint64(width)
	// Shrink to the smallest repeating element.
	for size > 2 {
		half := size / 2
		hm := uint64(1)<<half - 1
		if u&hm == u>>half&hm {
			size = half
			u &= hm
		} else {
			break
		}
	}
	ones := bits.OnesCount64(u)
	// Find the rotation that lays the ones out contiguously at the bottom of
	// the element; the hardware applies the inverse rotation.
	em := ^uint64(0)
	if size < 64 {
		em = uint64(1)<<size - 1
	}
	expected := uint64(1)<<ones - 1
	rot := -1
	for r := 0; r < int(size); r++ {
		rotated := u>>r | u<<(int(size)-r)
		if size < 64 {
			rotated &= em
		}
		if rotated&em == expected {
			rot = r
			break
		}
	}
	if rot < 0 {
		return 0, false
	}
	var n uint32
	if size == 64 {
		n = 1
	}
	immr := uint32((int(size) - rot) % int(size))
	imms := ^uint32(uint32(size*2-1))&0x3F | uint32(ones-1)
	return n<<12 | immr<<6 | imms, true
}

// encodeZDupMask fills the SVE2.1 logical-mask duplication: const, Zd.T.
// The immediate rides the thirteen N:immr:imms bits at 18..5 over the
// arrangement's element; the class carries no size field, the mask's own
// encoding names the element size.
func (in ExtInstr) encodeZDupMask(ops []ExtOperand) ([]byte, error) {
	imm, zd := ops[0], ops[1]
	if imm.Kind != ExtImm {
		return nil, fmt.Errorf("%s: operand 1 wants an immediate, got %s", in.Name, imm.Kind)
	}
	if imm.HasShift {
		return nil, fmt.Errorf("%s: the mask class takes no shift", in.Name)
	}
	if err := in.zVector(zd, 2); err != nil {
		return nil, err
	}
	if zd.Arr == ExtArrNone || zd.Arr == ExtArrQ || zd.Arr == ExtArrB {
		return nil, fmt.Errorf("%s: arrangement %s carries no mask form, want .H, .S or .D",
			in.Name, zd.Arr)
	}
	imm13, ok := extLogicalImm(imm.Imm, zd.Arr.elemBits())
	if !ok {
		return nil, fmt.Errorf("%s: immediate %d is not expressible as a logical immediate over %s",
			in.Name, imm.Imm, zd.Arr)
	}
	word := in.Word
	word = extSet(word, ExtField{5, 13}, imm13)
	word = extSet(word, extFieldRd, uint32(zd.Reg))
	return extWordLE(word), nil
}

// encodeZExt fills the SVE2.1 byte extract: imm, Zm.B, Zdn.B, Zdn.B.  The
// byte amount splits into imm8h at 20..16 and imm8l at 12..10; the quadword
// twin ZEXTQ, told by its row's Arr of .Q, carries three bits at 18..16
// instead.
func (in ExtInstr) encodeZExt(ops []ExtOperand) ([]byte, error) {
	imm, zm, zdn, rd := ops[0], ops[1], ops[2], ops[3]
	if imm.Kind != ExtImm {
		return nil, fmt.Errorf("%s: operand 1 wants an immediate, got %s", in.Name, imm.Kind)
	}
	if imm.HasShift {
		return nil, fmt.Errorf("%s: the extract class takes no shift", in.Name)
	}
	// The operands are locked to .B in both members while the row's own
	// Arr marks the quadword twin, so the vectors validate here rather
	// than through the row-arrangement rule zVector applies.
	for i, op := range []ExtOperand{zm, zdn, rd} {
		if op.Kind != ExtZReg {
			return nil, fmt.Errorf("%s: operand %d wants a scalable vector register, got %s",
				in.Name, i+2, op.Kind)
		}
		if op.Reg < 0 || op.Reg > 31 {
			return nil, fmt.Errorf("%s: operand %d is Z%d, outside Z0-Z31", in.Name, i+2, op.Reg)
		}
		if op.List != 0 {
			return nil, fmt.Errorf("%s: operand %d carries a list, which this form does not take",
				in.Name, i+2)
		}
	}
	if zdn.Reg != rd.Reg || zdn.Arr != rd.Arr {
		return nil, fmt.Errorf("%s: operands 3 and 4 want the same register Zdn, got Z%d and Z%d",
			in.Name, zdn.Reg, rd.Reg)
	}
	if zm.Arr != ExtArrB || zdn.Arr != ExtArrB {
		return nil, fmt.Errorf("%s: the extract class is locked to .B", in.Name)
	}
	word := in.Word
	word = extSet(word, extFieldRn, uint32(zm.Reg))
	word = extSet(word, extFieldRd, uint32(zdn.Reg))
	if in.Arr == ExtArrQ {
		if imm.Imm < 0 || imm.Imm > 7 {
			return nil, fmt.Errorf("%s: the quadword amount %d is outside the range 0..7",
				in.Name, imm.Imm)
		}
		word = extSet(word, ExtField{16, 3}, uint32(imm.Imm))
	} else {
		if imm.Imm < 0 || imm.Imm > 255 {
			return nil, fmt.Errorf("%s: the byte amount %d is outside the range 0..255",
				in.Name, imm.Imm)
		}
		// The byte amount splits imm8h into bits 20..16 and imm8l into
		// 12..10, the toolchain's own h<<16, l<<10 placement.
		word = extSet(word, ExtField{16, 5}, uint32(imm.Imm>>3))
		word = extSet(word, ExtField{10, 3}, uint32(imm.Imm&7))
	}
	return extWordLE(word), nil
}

// encodeZExtList fills the SME2 byte extract over a two-register list:
// imm, [Zn1.B, Zn2.B], Zd.B.  The three-bit amount rides 12..10 and the
// list's first register the first-source slot.
func (in ExtInstr) encodeZExtList(ops []ExtOperand) ([]byte, error) {
	imm, list, zd := ops[0], ops[1], ops[2]
	if imm.Kind != ExtImm {
		return nil, fmt.Errorf("%s: operand 1 wants an immediate, got %s", in.Name, imm.Kind)
	}
	if imm.HasShift {
		return nil, fmt.Errorf("%s: the extract class takes no shift", in.Name)
	}
	if imm.Imm < 0 || imm.Imm > 7 {
		return nil, fmt.Errorf("%s: the byte amount %d is outside the range 0..7", in.Name, imm.Imm)
	}
	if list.Kind != ExtZReg || list.Reg < 0 || list.Reg > 31 || list.Reg > 30 {
		return nil, fmt.Errorf("%s: operand 2 wants a two register list of Z registers", in.Name)
	}
	if list.List != 2 {
		return nil, fmt.Errorf("%s: operand 2 wants a two register list, got %d registers",
			in.Name, list.List)
	}
	if list.Arr != ExtArrB {
		return nil, fmt.Errorf("%s: operand 2 carries arrangement %s, want .B", in.Name, list.Arr)
	}
	if err := in.zVector(zd, 3); err != nil {
		return nil, err
	}
	if zd.Arr != ExtArrB {
		return nil, fmt.Errorf("%s: operand 3 carries arrangement %s, want .B", in.Name, zd.Arr)
	}
	word := in.Word
	word = extSet(word, ExtField{10, 3}, uint32(imm.Imm))
	word = extSet(word, extFieldRn, uint32(list.Reg))
	word = extSet(word, extFieldRd, uint32(zd.Reg))
	return extWordLE(word), nil
}

// encodePExt fills the SVE2.1 predicate extract: PNn[imm], Pd.T, or with a
// two-register list of consecutive predicates as the destination.  The
// counter rides the three-bit field at 7..5, the half index the two bits at
// 9..8, the destination the four-bit slot at 4..0.
func (in ExtInstr) encodePExt(ops []ExtOperand, list bool) ([]byte, error) {
	pn, pd := ops[0], ops[1]
	if pn.Kind != ExtPNReg {
		return nil, fmt.Errorf("%s: operand 1 wants a predicate-as-counter register, got %s",
			in.Name, pn.Kind)
	}
	if pn.Reg < 8 || pn.Reg > 15 {
		return nil, fmt.Errorf("%s: operand 1 is PN%d, outside PN8-PN15", in.Name, pn.Reg)
	}
	if !pn.HasLane {
		return nil, fmt.Errorf("%s: operand 1 wants a half index, PNn[imm]", in.Name)
	}
	if pn.Lane < 0 || pn.Lane > 3 {
		return nil, fmt.Errorf("%s: the half index %d is outside the range 0..3", in.Name, pn.Lane)
	}
	if pn.Qual != ExtQualNone || pn.Arr != ExtArrNone {
		return nil, fmt.Errorf("%s: operand 1 takes no qualifier or arrangement", in.Name)
	}
	arr := pd.Arr
	if list {
		if pd.Kind != ExtPReg || pd.List != 2 {
			return nil, fmt.Errorf("%s: operand 2 wants a two predicate list", in.Name)
		}
	} else {
		if err := in.predicateOperand(pd, 2, 0, 15, ExtArrNone); err != nil {
			return nil, err
		}
	}
	if pd.Reg < 0 || pd.Reg > 15 {
		return nil, fmt.Errorf("%s: operand 2 is P%d, outside P0-P15", in.Name, pd.Reg)
	}
	if list && pd.Reg > 14 {
		return nil, fmt.Errorf("%s: operand 2's list runs past P15", in.Name)
	}
	size, ok := arr.sizeBits()
	if !ok {
		return nil, fmt.Errorf("%s: arrangement %s has no size encoding in this class", in.Name, arr)
	}
	word := in.Word
	word = extSet(word, ExtField{5, 3}, uint32(pn.Reg-8))
	word = extSet(word, ExtField{8, 2}, uint32(pn.Lane))
	// The destination rides the four-bit slot at 3..0; bit 4 above it is
	// the class's own, fixed in the template.
	word = extSet(word, extFieldPd, uint32(pd.Reg))
	word = extSet(word, extSizeBHSD, size)
	return extWordLE(word), nil
}

// encodeFPConvert fills the SVE floating-point precision conversion: Zn.Tb,
// Pg/M or Pg/Z, Zd.T, where the row names both element sizes and the size
// pair bakes into its own word, so the operands' arrangements are validated
// against the row's metadata and nothing is encoded from them.
func (in ExtInstr) encodeFPConvert(ops []ExtOperand) ([]byte, error) {
	zn, pg, zd := ops[0], ops[1], ops[2]
	if err := in.zVector(zd, 3); err != nil {
		return nil, err
	}
	if err := in.fpConvertSource(zn, 1); err != nil {
		return nil, err
	}
	if err := in.predicateOperand(pg, 2, 0, 7, ExtArrNone); err != nil {
		return nil, err
	}
	pg.Arr = ExtArrNone
	want := in.PgQual
	if want != ExtQualMerging && want != ExtQualZeroing {
		want = ExtQualMerging
	}
	if pg.Qual != want {
		return nil, fmt.Errorf("%s: operand 2 wants the %s qualifier, got %q", in.Name, want.String(), pg.Qual)
	}
	word := in.Word
	word = extSet(word, extFieldRn, uint32(zn.Reg))
	word = extSet(word, extFieldPgN, uint32(pg.Reg))
	word = extSet(word, extFieldRd, uint32(zd.Reg))
	return extWordLE(word), nil
}

// fpConvertSource validates the conversion class's first operand: a plain
// Z register under the row's own source arrangement, one element size the
// row's metadata names rather than the destination's.
func (in ExtInstr) fpConvertSource(op ExtOperand, position int) error {
	if op.Kind != ExtZReg {
		return fmt.Errorf("%s: operand %d wants a scalable vector register, got %s",
			in.Name, position, op.Kind)
	}
	if op.Reg < 0 || op.Reg > 31 {
		return fmt.Errorf("%s: operand %d is Z%d, outside Z0-Z31", in.Name, position, op.Reg)
	}
	if op.HasLane {
		return fmt.Errorf("%s: operand %d carries the lane index %d, which this form does not take",
			in.Name, position, op.Lane)
	}
	if op.List != 0 {
		return fmt.Errorf("%s: operand %d carries a %d register list, which this form does not take",
			in.Name, position, op.List)
	}
	if op.Arr != in.SrcArr {
		return fmt.Errorf("%s: operand %d carries arrangement %s, want %s",
			in.Name, position, op.Arr, in.SrcArr)
	}
	return nil
}

// encodeZConvList fills the SVE2.1 precision conversion from a
// two-register list: Zn1.Tb (the dash pair), Zd.T.  The row names both
// element sizes and they bake into its word; the encoding carries the
// first register of the pair alone.
func (in ExtInstr) encodeZConvList(ops []ExtOperand) ([]byte, error) {
	zn, zd := ops[0], ops[1]
	// The dash list is this form's own spelling of its two sources, so the
	// plain-register guard runs without it and the length check below owns
	// the diagnostic.
	list := zn.List
	zn.List = 0
	err := in.fpConvertSource(zn, 1)
	zn.List = list
	if err != nil {
		return nil, err
	}
	if zn.List != 2 {
		return nil, fmt.Errorf("%s: operand 1 wants the two-register list [Zn1%s-Zn2%s]",
			in.Name, in.SrcArr, in.SrcArr)
	}
	if err := in.zVector(zd, 2); err != nil {
		return nil, err
	}
	word := in.Word
	word = extSet(word, extFieldRn, uint32(zn.Reg))
	word = extSet(word, extFieldRd, uint32(zd.Reg))
	return extWordLE(word), nil
}

// encodeZConvert fills the unpredicated width-pair precision convert:
// Zn.Tb, Zd.T.  The source is guarded against the row's SrcArr and the
// destination against its Arr, both element sizes therefore riding the
// row's word alone.
func (in ExtInstr) encodeZConvert(ops []ExtOperand) ([]byte, error) {
	zn, zd := ops[0], ops[1]
	if err := in.fpConvertSource(zn, 1); err != nil {
		return nil, err
	}
	if err := in.zVector(zd, 2); err != nil {
		return nil, err
	}
	word := in.Word
	word = extSet(word, extFieldRn, uint32(zn.Reg))
	word = extSet(word, extFieldRd, uint32(zd.Reg))
	return extWordLE(word), nil
}

// fpImmPair names the two constants a predicated FP immediate class takes,
// the set the mnemonic's own encoding fixes: the add and subtract classes
// take #0.5 and #1.0, the multiply class #0.5 and #2.0, and the maxima and
// minima #0.0 and #1.0.  ok is false for a mnemonic the table does not
// carry, which no registered row of the form is.
func fpImmPair(name string) (lo, hi float64, ok bool) {
	switch name {
	case "ZFADD", "ZFSUB", "ZFSUBR":
		return 0.5, 1.0, true
	case "ZFMUL":
		return 0.5, 2.0, true
	case "ZFMAX", "ZFMAXNM", "ZFMIN", "ZFMINNM":
		return 0.0, 1.0, true
	}
	return 0, 0, false
}

// fpImmText spells one of the class constants the way the statement wrote
// it, a bare decimal the error can quote.
func fpImmText(v float64) string {
	return strconv.FormatFloat(v, 'g', -1, 64)
}

// encodeFPImmPred fills the SVE FP arithmetic against a constant: const,
// Zdn.T, Pg/M, Zdn.T.  The class takes exactly two constants and one
// selector bit at bit 5 picks between them; the element size feeds
// bits 23..22 and the read-back operands must name one register.
func (in ExtInstr) encodeFPImmPred(ops []ExtOperand) ([]byte, error) {
	lo, hi, ok := fpImmPair(in.Name)
	if !ok {
		return nil, fmt.Errorf("%s: the mnemonic carries no floating-point immediate set", in.Name)
	}
	if ops[0].Kind != ExtFImm {
		return nil, fmt.Errorf("%s: operand 1 wants a floating-point immediate, got %s",
			in.Name, ops[0].Kind)
	}
	v := ops[0].Float()
	var sel uint32
	switch v {
	case lo:
		sel = 0
	case hi:
		sel = 1
	default:
		return nil, fmt.Errorf("%s: operand 1 wants #%s or #%s, got #%s",
			in.Name, fpImmText(lo), fpImmText(hi), fpImmText(v))
	}
	if err := in.fpDestReadBack(ops, 2, 4); err != nil {
		return nil, err
	}
	pg := ops[2]
	if err := in.predicateOperand(pg, 3, 0, 7, ExtArrNone); err != nil {
		return nil, err
	}
	pg.Arr = ExtArrNone
	if pg.Qual != ExtQualMerging {
		return nil, fmt.Errorf("%s: operand 3 wants the merging qualifier, got %q", in.Name, pg.Qual)
	}
	size, ok := fpSizeBits(ops[1].Arr)
	if !ok {
		return nil, fmt.Errorf("%s: operand 2 carries arrangement %s, want .H, .S or .D", in.Name, ops[1].Arr)
	}
	word := in.Word | size<<22
	word |= sel << 5
	word = extSet(word, extFieldPgN, uint32(pg.Reg))
	word = extSet(word, extFieldRd, uint32(ops[3].Reg))
	return extWordLE(word), nil
}

// encodeFPImmCompare fills the SVE FP compare against zero: #0.0, Zn.T,
// Pg/Z, Pd.T.  The constant is plus or minus zero, the shared arrangement
// feeds bits 23..22, and the four-bit predicate destination closes the
// word.
func (in ExtInstr) encodeFPImmCompare(ops []ExtOperand) ([]byte, error) {
	if ops[0].Kind != ExtFImm {
		return nil, fmt.Errorf("%s: operand 1 wants the floating-point constant #0.0, got %s",
			in.Name, ops[0].Kind)
	}
	if v := ops[0].Float(); v != 0 {
		return nil, fmt.Errorf("%s: operand 1 wants #0.0, got #%s", in.Name, fpImmText(v))
	}
	if err := in.zVector(ops[1], 2); err != nil {
		return nil, err
	}
	pg := ops[2]
	if err := in.predicateOperand(pg, 3, 0, 7, ExtArrNone); err != nil {
		return nil, err
	}
	pg.Arr = ExtArrNone
	if pg.Qual != ExtQualZeroing {
		return nil, fmt.Errorf("%s: operand 3 wants the zeroing qualifier, got %q", in.Name, pg.Qual)
	}
	pd := ops[3]
	if err := in.predicateOperand(pd, 4, 0, 15, ops[1].Arr); err != nil {
		return nil, err
	}
	size, ok := fpSizeBits(ops[1].Arr)
	if !ok {
		return nil, fmt.Errorf("%s: operand 2 carries arrangement %s, want .H, .S or .D", in.Name, ops[1].Arr)
	}
	word := in.Word | size<<22
	word = extSet(word, extFieldRn, uint32(ops[1].Reg))
	word = extSet(word, extFieldPgN, uint32(pg.Reg))
	word = extSet(word, extFieldPd, uint32(pd.Reg))
	return extWordLE(word), nil
}

// encodeFPImmCopy fills the SVE2.1 floating-point copy of a constant:
// const, Pg/M, Zd.T.  The constant is one of the FMOV immediate set, the
// thirteen-bit field at 20..16 carrying the wide governing predicate.
func (in ExtInstr) encodeFPImmCopy(ops []ExtOperand) ([]byte, error) {
	imm8, err := extChipFloat(in, ops[0], 1)
	if err != nil {
		return nil, err
	}
	pg := ops[1]
	if err := in.predicateOperand(pg, 2, 0, 15, ExtArrNone); err != nil {
		return nil, err
	}
	pg.Arr = ExtArrNone
	if pg.Qual != ExtQualMerging {
		return nil, fmt.Errorf("%s: operand 2 wants the merging qualifier, got %q", in.Name, pg.Qual)
	}
	if err := in.zVector(ops[2], 3); err != nil {
		return nil, err
	}
	size, ok := fpSizeBits(ops[2].Arr)
	if !ok {
		return nil, fmt.Errorf("%s: operand 3 carries arrangement %s, want .H, .S or .D", in.Name, ops[2].Arr)
	}
	word := in.Word | size<<22
	word = extSet(word, ExtField{16, 4}, uint32(pg.Reg))
	word = extSet(word, extFieldImm8, uint32(imm8))
	word = extSet(word, extFieldRd, uint32(ops[2].Reg))
	return extWordLE(word), nil
}

// encodeFPImmDup fills the SVE2.1 floating-point duplication of a constant:
// const, Zd.T, the imm8 field at bits 12..5 and no governing predicate.
func (in ExtInstr) encodeFPImmDup(ops []ExtOperand) ([]byte, error) {
	imm8, err := extChipFloat(in, ops[0], 1)
	if err != nil {
		return nil, err
	}
	if err := in.zVector(ops[1], 2); err != nil {
		return nil, err
	}
	size, ok := fpSizeBits(ops[1].Arr)
	if !ok {
		return nil, fmt.Errorf("%s: operand 2 carries arrangement %s, want .H, .S or .D", in.Name, ops[1].Arr)
	}
	word := in.Word | size<<22
	word = extSet(word, extFieldImm8, uint32(imm8))
	word = extSet(word, extFieldRd, uint32(ops[1].Reg))
	return extWordLE(word), nil
}

// fpRotation validates a rotation immediate, the 0, 90, 180 or 270 degrees
// the complex classes take (the add class alone drops 0 and 180), and
// returns its two-bit code.
func fpRotation(in ExtInstr, op ExtOperand, position int, add bool) (uint32, error) {
	if op.Kind != ExtImm {
		return 0, fmt.Errorf("%s: operand %d wants a rotation immediate, got %s",
			in.Name, position, op.Kind)
	}
	switch op.Imm {
	case 90:
		return 1, nil
	case 180:
		if add {
			break
		}
		return 2, nil
	case 270:
		return 3, nil
	case 0:
		if add {
			break
		}
		return 0, nil
	}
	if add {
		return 0, fmt.Errorf("%s: operand %d is $%d, want $90 or $270", in.Name, position, op.Imm)
	}
	return 0, fmt.Errorf("%s: operand %d is $%d, want $0, $90, $180 or $270", in.Name, position, op.Imm)
}

// encodeFPComplexAdd fills the SVE complex add against a rotated source:
// rot, Zm.T, Zdn.T, Pg/M, Zdn.T.  The 90-or-270 rotation rides one bit at
// bit 16, the source takes the first-source slot and the read-back
// destination the destination slot.
func (in ExtInstr) encodeFPComplexAdd(ops []ExtOperand) ([]byte, error) {
	rot, err := fpRotation(in, ops[0], 1, true)
	if err != nil {
		return nil, err
	}
	if err := in.zVector(ops[1], 2); err != nil {
		return nil, err
	}
	if err := in.fpDestReadBack(ops, 3, 5); err != nil {
		return nil, err
	}
	pg := ops[3]
	if err := in.predicateOperand(pg, 4, 0, 7, ExtArrNone); err != nil {
		return nil, err
	}
	pg.Arr = ExtArrNone
	if pg.Qual != ExtQualMerging {
		return nil, fmt.Errorf("%s: operand 4 wants the merging qualifier, got %q", in.Name, pg.Qual)
	}
	size, ok := fpSizeBits(ops[2].Arr)
	if !ok {
		return nil, fmt.Errorf("%s: operand 3 carries arrangement %s, want .H, .S or .D", in.Name, ops[2].Arr)
	}
	word := in.Word | size<<22
	if rot == 3 {
		word |= 1 << 16
	}
	word = extSet(word, extFieldRn, uint32(ops[1].Reg))
	word = extSet(word, extFieldPgN, uint32(pg.Reg))
	word = extSet(word, extFieldRd, uint32(ops[4].Reg))
	return extWordLE(word), nil
}

// encodeFPComplexMul fills the SVE complex multiply-accumulate over a
// governing predicate: rot, Zm.T, Zn.T, Pg/M, Zda.T.  The four-way
// rotation rides two bits at 14..13 and Zm takes the five-bit second-source
// slot at 20..16.
func (in ExtInstr) encodeFPComplexMul(ops []ExtOperand) ([]byte, error) {
	rot, err := fpRotation(in, ops[0], 1, false)
	if err != nil {
		return nil, err
	}
	for i := 1; i <= 2; i++ {
		if err := in.zVector(ops[i], i+1); err != nil {
			return nil, err
		}
	}
	if err := in.zVector(ops[4], 5); err != nil {
		return nil, err
	}
	pg := ops[3]
	if err := in.predicateOperand(pg, 4, 0, 7, ExtArrNone); err != nil {
		return nil, err
	}
	pg.Arr = ExtArrNone
	if pg.Qual != ExtQualMerging {
		return nil, fmt.Errorf("%s: operand 4 wants the merging qualifier, got %q", in.Name, pg.Qual)
	}
	size, ok := fpSizeBits(ops[1].Arr)
	if !ok {
		return nil, fmt.Errorf("%s: operand 2 carries arrangement %s, want .H, .S or .D", in.Name, ops[1].Arr)
	}
	word := in.Word | size<<22
	word |= rot << 13
	word = extSet(word, extFieldRm, uint32(ops[1].Reg))
	word = extSet(word, extFieldRn, uint32(ops[2].Reg))
	word = extSet(word, extFieldPgN, uint32(pg.Reg))
	word = extSet(word, extFieldRd, uint32(ops[4].Reg))
	return extWordLE(word), nil
}

// encodeFPComplexMulIdx fills the SVE complex multiply-accumulate by an
// indexed element: rot, Zm.T[idx], Zn.T, Zda.T.  The row's locked
// arrangement names both the index field's width and the register range it
// leaves: .H takes Zm0-Zm7 with a two-bit index at 20..19, .S Zm0-Zm15
// with a one-bit index at bit 20.
func (in ExtInstr) encodeFPComplexMulIdx(ops []ExtOperand) ([]byte, error) {
	rot, err := fpRotation(in, ops[0], 1, false)
	if err != nil {
		return nil, err
	}
	zm := ops[1]
	if zm.Kind != ExtZReg {
		return nil, fmt.Errorf("%s: operand 2 wants a scalable vector register, got %s",
			in.Name, zm.Kind)
	}
	if zm.Reg < 0 || zm.Reg > 31 {
		return nil, fmt.Errorf("%s: operand 2 is Z%d, outside Z0-Z31", in.Name, zm.Reg)
	}
	if zm.List != 0 {
		return nil, fmt.Errorf("%s: operand 2 carries a list, which this form does not take", in.Name)
	}
	if zm.Arr != in.Arr {
		return nil, fmt.Errorf("%s: operand 2 carries arrangement %s, want %s",
			in.Name, zm.Arr, in.Arr)
	}
	if !zm.HasLane {
		return nil, fmt.Errorf("%s: operand 2 wants an indexed element, Zm%s[imm]", in.Name, zm.Arr)
	}
	if err := in.zVector(ops[2], 3); err != nil {
		return nil, err
	}
	if err := in.zVector(ops[3], 4); err != nil {
		return nil, err
	}
	if ops[2].Arr != in.Arr || ops[3].Arr != in.Arr {
		return nil, fmt.Errorf("%s: operands 3 and 4 must carry the row's own arrangement %s", in.Name, in.Arr)
	}
	// The index and the register share the second-source slot, the index on
	// top: the row's own width fixes how many bits each takes.
	zmBits, laneBits := 3, 2
	if in.Arr == ExtArrS {
		zmBits, laneBits = 4, 1
	}
	if zm.Reg > (1<<zmBits)-1 {
		return nil, fmt.Errorf("%s: operand 2 is Z%d, outside Z0-Z%d in this class",
			in.Name, zm.Reg, (1<<zmBits)-1)
	}
	if zm.Lane < 0 || zm.Lane >= 1<<laneBits {
		return nil, fmt.Errorf("%s: the element index %d is outside the range 0..%d",
			in.Name, zm.Lane, (1<<laneBits)-1)
	}
	word := in.Word
	word |= rot << 10
	word |= uint32(zm.Reg) << 16
	word |= uint32(zm.Lane) << (16 + zmBits)
	word = extSet(word, extFieldRn, uint32(ops[2].Reg))
	word = extSet(word, extFieldRd, uint32(ops[3].Reg))
	return extWordLE(word), nil
}

// encodeFPTmad fills the SVE2 triangular multiply-add against a rotated
// source: imm, Zm.T, Zdn.T, Zdn.T.  The rotation index runs 0..7 in the
// imm3 field at bits 18..16 and the read-back operands name one register.
func (in ExtInstr) encodeFPTmad(ops []ExtOperand) ([]byte, error) {
	if ops[0].Kind != ExtImm {
		return nil, fmt.Errorf("%s: operand 1 wants a rotation immediate, got %s",
			in.Name, ops[0].Kind)
	}
	if ops[0].Imm < 0 || ops[0].Imm > 7 {
		return nil, fmt.Errorf("%s: operand 1 is $%d, outside the range 0..7", in.Name, ops[0].Imm)
	}
	if err := in.zVector(ops[1], 2); err != nil {
		return nil, err
	}
	if err := in.fpDestReadBack(ops, 3, 4); err != nil {
		return nil, err
	}
	size, ok := fpSizeBits(ops[1].Arr)
	if !ok {
		return nil, fmt.Errorf("%s: operand 2 carries arrangement %s, want .H, .S or .D", in.Name, ops[1].Arr)
	}
	word := in.Word | size<<22
	word = extSet(word, ExtField{16, 3}, uint32(ops[0].Imm))
	word = extSet(word, extFieldRn, uint32(ops[1].Reg))
	word = extSet(word, extFieldRd, uint32(ops[3].Reg))
	return extWordLE(word), nil
}

// fpDestReadBack validates the destination's spelled source copy, the two
// operands at positions a and b of a read-back form: both scalable vectors
// under one arrangement, naming one register the encoding carries once.
func (in ExtInstr) fpDestReadBack(ops []ExtOperand, a, b int) error {
	for _, pos := range []int{a, b} {
		if err := in.zVector(ops[pos-1], pos); err != nil {
			return err
		}
	}
	if ops[a-1].Reg != ops[b-1].Reg || ops[a-1].Arr != ops[b-1].Arr {
		return fmt.Errorf("%s: operands %d and %d must name the same register Zdn", in.Name, a, b)
	}
	return nil
}

// fpSizeBits maps an arrangement onto the FP ladder's size field at
// bits 23..22, which carries no .B: H=01, S=10, D=11.
func fpSizeBits(arr ExtArrangement) (uint32, bool) {
	if arr < ExtArrH || arr > ExtArrD {
		return 0, false
	}
	return uint32(arr) - 1, true
}

// ARM64ChipFloat ports the toolchain's chipfloat7 (asm7.go), the 8-bit FMOV
// immediate field for a double whose low 48 mantissa bits are zero and whose
// exponent sits in the -3..4 band: bit 7 the sign, bit 6 the
// negative-exponent flag and bits 5..0 the exponent tail plus mantissa top.
// It reports -1 when e admits no such encoding, which plus and minus zero
// never do, the band excludes them.  This is the one implementation of the
// encoding in the module: the assembler's immediate paths call it rather than
// carrying a port of their own.
func ARM64ChipFloat(e float64) int {
	ei := math.Float64bits(e)
	l := uint32(ei)
	h := uint32(ei >> 32)
	if l != 0 || h&0xffff != 0 {
		return -1
	}
	h1 := h & 0x7fc00000
	if h1 != 0x40000000 && h1 != 0x3fc00000 {
		return -1
	}
	n := 0
	if h&0x80000000 != 0 {
		n |= 1 << 7
	}
	if h1 == 0x3fc00000 {
		n |= 1 << 6
	}
	n |= int((h >> 16) & 0x3f)
	return n
}

// extChipFloat encodes the FMOV immediate the FP copy and duplication
// classes take: ARM64ChipFloat's 8-bit form, reached through the operand
// validation the classes owe their diagnostics.
func extChipFloat(in ExtInstr, op ExtOperand, position int) (int, error) {
	if op.Kind != ExtFImm {
		return 0, fmt.Errorf("%s: operand %d wants a floating-point immediate, got %s",
			in.Name, position, op.Kind)
	}
	e := op.Float()
	n := ARM64ChipFloat(e)
	if n < 0 {
		return 0, fmt.Errorf("%s: operand %d (#%s) is not one of the floating-point immediates",
			in.Name, position, fpImmText(e))
	}
	return n, nil
}

// encodeNarrow fills the two-to-one narrowing form: Zm.T2, Zn.T2, Zd.T,
// where T is one step below T2.  The wide sources combine and the
// destination keeps the high half of each result; the single size field
// serves both widths, the wide ladder on the sources and the narrow ladder
// on the destination carrying the same value, so the arrangement pair is
// validated as a whole.
func (in ExtInstr) encodeNarrow(ops []ExtOperand) ([]byte, error) {
	zm, zn, zd := ops[0], ops[1], ops[2]
	for i, op := range []ExtOperand{zm, zn, zd} {
		if err := in.zVector(op, i+1); err != nil {
			return nil, err
		}
	}
	if zm.Arr != zn.Arr {
		return nil, fmt.Errorf("%s: operands 1 and 2 carry arrangements %s and %s, they must match",
			in.Name, zm.Arr, zn.Arr)
	}
	if zm.Arr < ExtArrH || zm.Arr > ExtArrD {
		return nil, fmt.Errorf("%s: the wide sources carry arrangement %s, want .H, .S or .D",
			in.Name, zm.Arr)
	}
	if zd.Arr != zm.Arr-1 {
		return nil, fmt.Errorf("%s: the destination carries arrangement %s, want %s",
			in.Name, zd.Arr, zm.Arr-1)
	}
	size, _ := zm.Arr.sizeBits()
	word := in.Word
	word = extSet(word, extFieldRm, uint32(zm.Reg))
	word = extSet(word, extFieldRn, uint32(zn.Reg))
	word = extSet(word, extFieldRd, uint32(zd.Reg))
	word = extSet(word, in.Size, size)
	return extWordLE(word), nil
}

// encodeQuadReduce fills the SVE2.1 quadword reduction, the accumulator
// first: Zdn.T, Pg (bare), Vn.T2.  The scalable vector register accumulates
// the reduction of the quadword vector, whose counted spelling (.B16, .H8,
// .S4, .D2) names the lane width the class reduces over and must match the
// accumulator's arrangement; the encoding carries the accumulator's own
// size field.  The fields mirror the reduction class: Zdn in the
// first-source slot, the predicate in the narrow governing field, the
// vector in the destination slot.
func (in ExtInstr) encodeQuadReduce(ops []ExtOperand) ([]byte, error) {
	zdn, pg, vn := ops[0], ops[1], ops[2]
	if err := in.zVector(zdn, 1); err != nil {
		return nil, err
	}
	if err := in.barePredicate(pg, 2, 0, 7); err != nil {
		return nil, err
	}
	if vn.Kind != ExtVReg {
		return nil, fmt.Errorf("%s: operand 3 wants a SIMD register, got %s",
			in.Name, vn.Kind)
	}
	if vn.Reg < 0 || vn.Reg > 31 {
		return nil, fmt.Errorf("%s: operand 3 is V%d, outside V0-V31", in.Name, vn.Reg)
	}
	if vn.Qual != ExtQualNone {
		return nil, fmt.Errorf("%s: operand 3 takes no qualifier, got %q", in.Name, vn.Qual)
	}
	if vn.Arr == ExtArrNone {
		return nil, fmt.Errorf("%s: operand 3 carries no quadword suffix, want .B16, .H8, .S4 or .D2",
			in.Name)
	}
	if vn.Arr != zdn.Arr {
		return nil, fmt.Errorf("%s: operand 3 carries arrangement %s, want %s",
			in.Name, vn.Arr, zdn.Arr)
	}
	size, err := in.zSize(zdn.Arr)
	if err != nil {
		return nil, err
	}
	word := in.Word
	word = extSet(word, extFieldRn, uint32(zdn.Reg))
	word = extSet(word, extFieldPgN, uint32(pg.Reg))
	word = extSet(word, extFieldRd, uint32(vn.Reg))
	if size != 0 {
		word = extSet(word, in.Size, size)
	}
	return extWordLE(word), nil
}

// encodeShiftWide fills the wide-vector shift: Zm.D, Zn.T, Zd.T.  The shift
// amounts ride a double-width vector locked to .D while the shifted data
// carries one shared narrower arrangement, which feeds the size field.
func (in ExtInstr) encodeShiftWide(ops []ExtOperand) ([]byte, error) {
	zm, zn, zd := ops[0], ops[1], ops[2]
	if err := in.zVector(zm, 1); err != nil {
		return nil, err
	}
	if zm.Arr != ExtArrD {
		return nil, fmt.Errorf("%s: operand 1 carries arrangement %s, want .D",
			in.Name, zm.Arr)
	}
	if err := in.zVector(zn, 2); err != nil {
		return nil, err
	}
	if err := in.zVector(zd, 3); err != nil {
		return nil, err
	}
	if zn.Arr != zd.Arr {
		return nil, fmt.Errorf("%s: operands 2 and 3 carry arrangements %s and %s, they must match",
			in.Name, zn.Arr, zd.Arr)
	}
	size, err := in.zSize(zn.Arr)
	if err != nil {
		return nil, err
	}
	word := in.Word
	word = extSet(word, extFieldRm, uint32(zm.Reg))
	word = extSet(word, extFieldRn, uint32(zn.Reg))
	word = extSet(word, extFieldRd, uint32(zd.Reg))
	if size != 0 {
		word = extSet(word, in.Size, size)
	}
	return extWordLE(word), nil
}

// encodeThreeSource fills the SVE2 three-source bitwise form: Za.D, Zm.D,
// Zdn.D, Zdn.D, the destination read back, the whole class locked to
// quadwords.  Operands 3 and 4 name the same register and the encoding
// carries it once, in the destination slot.
func (in ExtInstr) encodeThreeSource(ops []ExtOperand) ([]byte, error) {
	za, zm, zdn := ops[0], ops[1], ops[2]
	if err := in.zVector(za, 1); err != nil {
		return nil, err
	}
	if err := in.zVector(zm, 2); err != nil {
		return nil, err
	}
	if err := in.zVector(zdn, 3); err != nil {
		return nil, err
	}
	if err := in.zVector(ops[3], 4); err != nil {
		return nil, err
	}
	if ops[3].Reg != zdn.Reg || ops[3].Arr != zdn.Arr {
		return nil, fmt.Errorf("%s: operands 3 and 4 are the same register Zdn, got Z%d and Z%d",
			in.Name, zdn.Reg, ops[3].Reg)
	}
	word := in.Word
	word = extSet(word, extFieldRn, uint32(za.Reg))
	word = extSet(word, extFieldRm, uint32(zm.Reg))
	word = extSet(word, extFieldRd, uint32(zdn.Reg))
	return extWordLE(word), nil
}

// encodeConvert fills the SVE2 BFloat16 convert with a governing
// predicate: Zn.S, Pg{M or Z}, Zd.H, the source locked to .S and the
// destination to .H, the qualifier the row's PgQual names.
func (in ExtInstr) encodeConvert(ops []ExtOperand) ([]byte, error) {
	if err := in.zVector(ops[0], 1); err != nil {
		return nil, err
	}
	if ops[0].Arr != ExtArrS {
		return nil, fmt.Errorf("%s: operand 1 carries arrangement %s, want .S", in.Name, ops[0].Arr)
	}
	pg := ops[1]
	if err := in.predicateOperand(pg, 2, 0, 7, ExtArrNone); err != nil {
		return nil, err
	}
	pg.Arr = ExtArrNone
	want := in.PgQual
	if want != ExtQualMerging && want != ExtQualZeroing {
		want = ExtQualMerging
	}
	if pg.Qual != want {
		return nil, fmt.Errorf("%s: operand 2 wants the %s qualifier, got %q", in.Name, want.String(), pg.Qual)
	}
	if err := in.zVector(ops[2], 3); err != nil {
		return nil, err
	}
	if ops[2].Arr != ExtArrH {
		return nil, fmt.Errorf("%s: operand 3 carries arrangement %s, want .H", in.Name, ops[2].Arr)
	}
	word := in.Word
	word = extSet(word, extFieldPn, uint32(ops[0].Reg))
	word = extSet(word, extFieldPgN, uint32(pg.Reg))
	word = extSet(word, extFieldRd, uint32(ops[2].Reg))
	return extWordLE(word), nil
}

// encodeMulPred fills the SVE2 BFloat16 multiply-accumulate with an
// independent destination: Zm.H, Zn.H, Pg/M, Zda.H.
func (in ExtInstr) encodeMulPred(ops []ExtOperand) ([]byte, error) {
	zm, zn, pg, zda := ops[0], ops[1], ops[2], ops[3]
	if err := in.zVector(zm, 1); err != nil {
		return nil, err
	}
	if zm.Arr != ExtArrH {
		return nil, fmt.Errorf("%s: operand 1 carries arrangement %s, want .H", in.Name, zm.Arr)
	}
	if err := in.zVector(zn, 2); err != nil {
		return nil, err
	}
	if zn.Arr != ExtArrH {
		return nil, fmt.Errorf("%s: operand 2 carries arrangement %s, want .H", in.Name, zn.Arr)
	}
	if err := in.predicateOperand(pg, 3, 0, 7, ExtArrNone); err != nil {
		return nil, err
	}
	if pg.Qual != ExtQualMerging {
		return nil, fmt.Errorf("%s: operand 3 wants the merging qualifier, got %q", in.Name, pg.Qual)
	}
	if err := in.zVector(zda, 4); err != nil {
		return nil, err
	}
	if zda.Arr != ExtArrH {
		return nil, fmt.Errorf("%s: operand 4 carries arrangement %s, want .H", in.Name, zda.Arr)
	}
	word := in.Word
	word = extSet(word, extFieldRm, uint32(zm.Reg))
	word = extSet(word, extFieldRn, uint32(zn.Reg))
	word = extSet(word, extFieldPgN, uint32(pg.Reg))
	word = extSet(word, extFieldRd, uint32(zda.Reg))
	return extWordLE(word), nil
}

// encodeMulAcc fills the SVE FP multiply-accumulate over a governing
// predicate: Za.T, Zn.T, Pg/M, Zda.T under the row's locked arrangement,
// whose FP size bits at bits 23..22 ride the word itself.  The first spelled
// operand (the addend of the FMAD family, the multiply source of the FMLA
// family; the class spells both the same slots) rides the second-source slot
// at bits 20..16, the second the first-source slot and the last the
// destination slot.
func (in ExtInstr) encodeMulAcc(ops []ExtOperand) ([]byte, error) {
	za, zn, pg, zda := ops[0], ops[1], ops[2], ops[3]
	if err := in.zVector(za, 1); err != nil {
		return nil, err
	}
	if err := in.zVector(zn, 2); err != nil {
		return nil, err
	}
	if in.Arr == ExtArrNone && zn.Arr != za.Arr {
		return nil, fmt.Errorf("%s: operands 1 and 2 carry arrangements %s and %s, they must match",
			in.Name, za.Arr, zn.Arr)
	}
	if err := in.predicateOperand(pg, 3, 0, 7, ExtArrNone); err != nil {
		return nil, err
	}
	if want := in.PgQual; pg.Qual != want {
		return nil, fmt.Errorf("%s: operand 3 wants the %s qualifier, got %q",
			in.Name, qualifierWord(want), pg.Qual)
	}
	if err := in.zVector(zda, 4); err != nil {
		return nil, err
	}
	size, err := in.zSize(za.Arr, zn.Arr, zda.Arr)
	if err != nil {
		return nil, err
	}
	word := in.Word
	word = extSet(word, extFieldRm, uint32(za.Reg))
	word = extSet(word, extFieldRn, uint32(zn.Reg))
	word = extSet(word, extFieldPgN, uint32(pg.Reg))
	word = extSet(word, extFieldRd, uint32(zda.Reg))
	if size != 0 {
		word = extSet(word, in.Size, size)
	}
	return extWordLE(word), nil
}

// encodeZMad fills the SVE2.1 integer multiply-accumulate: Zn.T, Zm.T, Pg/M,
// Zda.T, the sources in the order written (the first in the first-source
// slot, the second in the second-source slot) and the accumulator last.
func (in ExtInstr) encodeZMad(ops []ExtOperand) ([]byte, error) {
	zn, zm, pg, zda := ops[0], ops[1], ops[2], ops[3]
	if err := in.zVector(zn, 1); err != nil {
		return nil, err
	}
	if err := in.zVector(zm, 2); err != nil {
		return nil, err
	}
	if err := in.predicateOperand(pg, 3, 0, 7, ExtArrNone); err != nil {
		return nil, err
	}
	if pg.Arr != ExtArrNone {
		return nil, fmt.Errorf("%s: the governing predicate carries no arrangement suffix, got %s",
			in.Name, pg.Arr)
	}
	if want := in.PgQual; pg.Qual != want {
		return nil, fmt.Errorf("%s: operand 3 wants the %s qualifier, got %q",
			in.Name, want, pg.Qual)
	}
	if err := in.zVector(zda, 4); err != nil {
		return nil, err
	}
	size, err := in.zSize(zn.Arr, zm.Arr, zda.Arr)
	if err != nil {
		return nil, err
	}
	word := in.Word
	word = extSet(word, extFieldRn, uint32(zn.Reg))
	word = extSet(word, extFieldRm, uint32(zm.Reg))
	word = extSet(word, extFieldPgN, uint32(pg.Reg))
	word = extSet(word, extFieldRd, uint32(zda.Reg))
	if size != 0 {
		word = extSet(word, in.Size, size)
	}
	return extWordLE(word), nil
}

// encodeZLogicalSource fills the SVE2.1 bitwise immediate form: the AArch64
// logical immediate over the element, Zdn.T, Zdn.T, the destination copy
// spelled and encoded once.  The element size rides the immediate's own
// N:immr:imms pattern, so nothing else carries a size.
func (in ExtInstr) encodeZLogicalSource(ops []ExtOperand) ([]byte, error) {
	imm, zdn := ops[0], ops[1]
	if imm.Kind != ExtImm {
		return nil, fmt.Errorf("%s: operand 1 wants an immediate, got %s", in.Name, imm.Kind)
	}
	if imm.HasShift {
		return nil, fmt.Errorf("%s: the bitwise immediate class takes no shift", in.Name)
	}
	if err := in.zVector(zdn, 2); err != nil {
		return nil, err
	}
	if err := in.zVector(ops[2], 3); err != nil {
		return nil, err
	}
	if ops[2].Reg != zdn.Reg || ops[2].Arr != zdn.Arr {
		return nil, fmt.Errorf("%s: operands 2 and 3 are the same register Zdn, got Z%d and Z%d",
			in.Name, zdn.Reg, ops[2].Reg)
	}
	if zdn.Arr == ExtArrNone || zdn.Arr == ExtArrQ || zdn.Arr == ExtArrB {
		return nil, fmt.Errorf("%s: arrangement %s carries no logical immediate form, want .H, .S or .D",
			in.Name, zdn.Arr)
	}
	imm13, ok := extLogicalImm(imm.Imm, zdn.Arr.elemBits())
	if !ok {
		return nil, fmt.Errorf("%s: immediate %d is not expressible as a logical immediate over %s",
			in.Name, imm.Imm, zdn.Arr)
	}
	word := in.Word
	word = extSet(word, ExtField{5, 13}, imm13)
	word = extSet(word, extFieldRd, uint32(zdn.Reg))
	return extWordLE(word), nil
}

// encodeWidenMul fills the SVE2 widening multiply and dot wall: Zm.Tb, Zn.Tb,
// Zd.T, the sources under the row's locked narrow arrangement and the
// destination the row's width pair names, its size bits baked into the word.
func (in ExtInstr) encodeWidenMul(ops []ExtOperand) ([]byte, error) {
	zm, zn, zd := ops[0], ops[1], ops[2]
	if err := in.zVector(zm, 1); err != nil {
		return nil, err
	}
	if err := in.zVector(zn, 2); err != nil {
		return nil, err
	}
	if err := in.zDestPair(zd, 3); err != nil {
		return nil, err
	}
	word := in.Word
	word = extSet(word, extFieldRm, uint32(zm.Reg))
	word = extSet(word, extFieldRn, uint32(zn.Reg))
	word = extSet(word, extFieldRd, uint32(zd.Reg))
	return extWordLE(word), nil
}

// encodeExtractNarrow fills the SVE2.1 saturating narrowing extract: Zn.Tb,
// Zd.T, both arrangements locked per row with the size bits baked.
func (in ExtInstr) encodeExtractNarrow(ops []ExtOperand) ([]byte, error) {
	zn, zd := ops[0], ops[1]
	if err := in.zVector(zn, 1); err != nil {
		return nil, err
	}
	if err := in.zDestPair(zd, 2); err != nil {
		return nil, err
	}
	word := in.Word
	word = extSet(word, extFieldRn, uint32(zn.Reg))
	word = extSet(word, extFieldRd, uint32(zd.Reg))
	return extWordLE(word), nil
}

// encodeAccLong fills the SVE2 pairwise accumulating lengthen: Zd.T, Pg/M,
// Zn.Tb, the narrow accumulator spelled first and the wide source last, one
// element step above it.
func (in ExtInstr) encodeAccLong(ops []ExtOperand) ([]byte, error) {
	zd, pg, zn := ops[0], ops[1], ops[2]
	if err := in.zDestPair(zd, 1); err != nil {
		return nil, err
	}
	if err := in.predicateOperand(pg, 2, 0, 7, ExtArrNone); err != nil {
		return nil, err
	}
	if pg.Arr != ExtArrNone {
		return nil, fmt.Errorf("%s: the governing predicate carries no arrangement suffix, got %s",
			in.Name, pg.Arr)
	}
	if want := in.PgQual; pg.Qual != want {
		return nil, fmt.Errorf("%s: operand 2 wants the %s qualifier, got %q",
			in.Name, qualifierWord(want), pg.Qual)
	}
	if err := in.zVector(zn, 3); err != nil {
		return nil, err
	}
	word := in.Word
	word = extSet(word, extFieldRn, uint32(zd.Reg))
	word = extSet(word, extFieldPgN, uint32(pg.Reg))
	word = extSet(word, extFieldRd, uint32(zn.Reg))
	return extWordLE(word), nil
}

// encodeAddWide fills the SVE2 add-wide class: Zm.Tb, Zn.T, Zd.T, the narrow
// first source one element step below the wide second source and the
// destination, whose shared arrangement fills the size field.
func (in ExtInstr) encodeAddWide(ops []ExtOperand) ([]byte, error) {
	zm, zn, zd := ops[0], ops[1], ops[2]
	if err := in.zVector(zn, 2); err != nil {
		return nil, err
	}
	if err := in.zVector(zd, 3); err != nil {
		return nil, err
	}
	if zd.Arr != zn.Arr {
		return nil, fmt.Errorf("%s: operands 2 and 3 carry arrangements %s and %s, they must match",
			in.Name, zn.Arr, zd.Arr)
	}
	if zn.Arr < ExtArrH || zn.Arr > ExtArrD {
		return nil, fmt.Errorf("%s: the wide pair carries arrangement %s, want .H, .S or .D",
			in.Name, zn.Arr)
	}
	if zm.Kind != ExtZReg {
		return nil, fmt.Errorf("%s: operand 1 wants a scalable vector register, got %s",
			in.Name, zm.Kind)
	}
	if zm.Reg < 0 || zm.Reg > 31 {
		return nil, fmt.Errorf("%s: operand 1 is Z%d, outside Z0-Z31", in.Name, zm.Reg)
	}
	if zm.Arr != zn.Arr-1 {
		return nil, fmt.Errorf("%s: operand 1 carries arrangement %s, want one element step below %s",
			in.Name, zm.Arr, zn.Arr)
	}
	size, ok := zn.Arr.sizeBits()
	if !ok {
		return nil, fmt.Errorf("%s: arrangement %s has no size encoding in this class",
			in.Name, zn.Arr)
	}
	word := in.Word
	word = extSet(word, extFieldRm, uint32(zm.Reg))
	word = extSet(word, extFieldRn, uint32(zn.Reg))
	word = extSet(word, extFieldRd, uint32(zd.Reg))
	word = extSet(word, in.Size, size)
	return extWordLE(word), nil
}

// encodeIndexed fills the same-width indexed multiply wall and its rotated
// twin: Zm.T[i], Zn.T, Zda.T, the index riding the two bits above the
// register in the second-source slot.  rotOffset names the position the
// rotation immediate occupies, 0 for the plain form and 1 where it leads.
func (in ExtInstr) encodeIndexed(ops []ExtOperand, rotOffset int) ([]byte, error) {
	if rotOffset == 1 {
		if err := in.rotOperand(ops[0]); err != nil {
			return nil, err
		}
	}
	zm, zn, zda := ops[rotOffset], ops[rotOffset+1], ops[rotOffset+2]
	if zm.Kind != ExtZReg {
		return nil, fmt.Errorf("%s: operand %d wants a scalable vector register, got %s",
			in.Name, rotOffset+1, zm.Kind)
	}
	if zm.Reg < 0 || zm.Reg > 7 {
		return nil, fmt.Errorf("%s: operand %d is Z%d, outside Z0-Z7 in this class",
			in.Name, rotOffset+1, zm.Reg)
	}
	if !zm.HasLane {
		return nil, fmt.Errorf("%s: operand %d wants an indexed lane, Z%d.%s[i]",
			in.Name, rotOffset+1, zm.Reg, zm.Arr)
	}
	hi := 3
	if dest := in.Arr2; dest == ExtArrD || (dest == ExtArrNone && in.Arr == ExtArrD) {
		hi = 1
	}
	if zm.Lane < 0 || zm.Lane > hi {
		return nil, fmt.Errorf("%s: the lane index %d is outside the range 0..%d",
			in.Name, zm.Lane, hi)
	}
	if err := in.zVector(zn, rotOffset+2); err != nil {
		return nil, err
	}
	if err := in.zDestPair(zda, rotOffset+3); err != nil {
		return nil, err
	}
	word := in.Word
	word = extSet(word, extFieldRm, uint32(zm.Reg)|uint32(zm.Lane)<<3)
	word = extSet(word, extFieldRn, uint32(zn.Reg))
	word = extSet(word, extFieldRd, uint32(zda.Reg))
	return extWordLE(word), nil
}

// encodeRotateVec fills the rotated complex multiply by a whole vector: the
// rotation immediate, Zm.T, Zn.T, Zda.T.
func (in ExtInstr) encodeRotateVec(ops []ExtOperand) ([]byte, error) {
	if err := in.rotOperand(ops[0]); err != nil {
		return nil, err
	}
	zm, zn, zda := ops[1], ops[2], ops[3]
	if err := in.zVector(zm, 2); err != nil {
		return nil, err
	}
	if err := in.zVector(zn, 3); err != nil {
		return nil, err
	}
	if err := in.zDestPair(zda, 4); err != nil {
		return nil, err
	}
	word := in.Word
	word = extSet(word, extFieldRm, uint32(zm.Reg))
	word = extSet(word, extFieldRn, uint32(zn.Reg))
	word = extSet(word, extFieldRd, uint32(zda.Reg))
	return extWordLE(word), nil
}

// encodeCAdd fills the rotated complex add: the rotation immediate, Zn.T,
// Zd.T, Zd.T, the destination spelled twice and encoded once.
func (in ExtInstr) encodeCAdd(ops []ExtOperand) ([]byte, error) {
	if err := in.rotOperand(ops[0]); err != nil {
		return nil, err
	}
	zn, zd := ops[1], ops[2]
	if err := in.zVector(zn, 2); err != nil {
		return nil, err
	}
	if err := in.zDestPair(zd, 3); err != nil {
		return nil, err
	}
	if ops[3].Kind != ExtZReg {
		return nil, fmt.Errorf("%s: operand 4 wants a scalable vector register, got %s",
			in.Name, ops[3].Kind)
	}
	if ops[3].Reg != zd.Reg || ops[3].Arr != zd.Arr {
		return nil, fmt.Errorf("%s: operands 3 and 4 are the same register Zd, got Z%d and Z%d",
			in.Name, zd.Reg, ops[3].Reg)
	}
	word := in.Word
	word = extSet(word, extFieldRn, uint32(zn.Reg))
	word = extSet(word, extFieldRd, uint32(zd.Reg))
	return extWordLE(word), nil
}

// rotOperand validates the rotation immediate a complex-arithmetic row takes:
// exactly the constant its class word bakes.
func (in ExtInstr) rotOperand(op ExtOperand) error {
	if op.Kind != ExtImm {
		return fmt.Errorf("%s: operand 1 wants a rotation immediate, got %s", in.Name, op.Kind)
	}
	if op.Imm != int64(in.Rot) {
		return fmt.Errorf("%s: the rotation immediate is %d, want %d", in.Name, op.Imm, in.Rot)
	}
	return nil
}

// encodeCompareImm fills the compare-with-immediate class: imm, Zn.T, Pg/Z,
// Pd.T.  The signed imm5 rides the second-source slot; the reversed
// comparisons (HS, HI) encode the element-size complement of the constant.
func (in ExtInstr) encodeCompareImm(ops []ExtOperand) ([]byte, error) {
	imm, zn, pg, pd := ops[0], ops[1], ops[2], ops[3]
	if imm.Kind != ExtImm {
		return nil, fmt.Errorf("%s: operand 1 wants an immediate, got %s", in.Name, imm.Kind)
	}
	if err := in.zVector(zn, 2); err != nil {
		return nil, err
	}
	if err := in.predicateOperand(pg, 3, 0, 7, ExtArrNone); err != nil {
		return nil, err
	}
	if pg.Qual != ExtQualZeroing {
		return nil, fmt.Errorf("%s: operand 3 wants the zeroing qualifier, got %q", in.Name, pg.Qual)
	}
	if pd.Kind != ExtPReg {
		return nil, fmt.Errorf("%s: operand 4 wants a predicate register, got %s", in.Name, pd.Kind)
	}
	if pd.Reg < 0 || pd.Reg > 15 {
		return nil, fmt.Errorf("%s: operand 4 is P%d, outside P0-P15", in.Name, pd.Reg)
	}
	if pd.Arr != zn.Arr {
		return nil, fmt.Errorf("%s: operand 4 carries arrangement %s, want %s", in.Name, pd.Arr, zn.Arr)
	}
	size, err := in.zSize(zn.Arr)
	if err != nil {
		return nil, err
	}
	v := imm.Imm
	if in.Word&0x01000000 == 0 {
		// The reversed comparisons encode the element-size complement.
		if v < 0 || v >= int64(zn.Arr.elemBits()) {
			return nil, fmt.Errorf("%s: immediate %d is outside the range 0..%d over %s",
				in.Name, v, zn.Arr.elemBits()-1, zn.Arr)
		}
		v = int64(zn.Arr.elemBits()) - 1 - v
	} else if v < -16 || v > 15 {
		return nil, fmt.Errorf("%s: immediate %d is outside the signed 5-bit range -16..15", in.Name, v)
	}
	word := in.Word
	word = extSet(word, extFieldRm, uint32(v)&0x1f)
	word = extSet(word, extFieldRn, uint32(zn.Reg))
	word = extSet(word, extFieldPgN, uint32(pg.Reg))
	word = extSet(word, extFieldPd, uint32(pd.Reg))
	if size != 0 {
		word = extSet(word, in.Size, size)
	}
	return extWordLE(word), nil
}

// encodeLastScalar fills the last-active-element reads whose destination is
// a SIMD register (the B, H, S and D spellings) or a general one (the W
// spellings): Zn.T, Pg, Vd or Rd.
func (in ExtInstr) encodeLastScalar(ops []ExtOperand, simd bool) ([]byte, error) {
	zn, pg, dest := ops[0], ops[1], ops[2]
	if err := in.zVector(zn, 1); err != nil {
		return nil, err
	}
	if err := in.predicateOperand(pg, 2, 0, 7, ExtArrNone); err != nil {
		return nil, err
	}
	if pg.Arr != ExtArrNone || pg.Qual != ExtQualNone {
		return nil, fmt.Errorf("%s: operand 2 takes no suffix, got %s%s", in.Name, pg.Arr, pg.Qual)
	}
	if simd {
		if dest.Kind != ExtVReg {
			return nil, fmt.Errorf("%s: operand 3 wants a SIMD register, got %s", in.Name, dest.Kind)
		}
		if dest.Reg < 0 || dest.Reg > 31 {
			return nil, fmt.Errorf("%s: operand 3 is V%d, outside V0-V31", in.Name, dest.Reg)
		}
	} else {
		if dest.Kind != ExtGReg {
			return nil, fmt.Errorf("%s: operand 3 wants a general register, got %s", in.Name, dest.Kind)
		}
		if dest.Reg < 0 || dest.Reg > 30 {
			return nil, fmt.Errorf("%s: operand 3 is R%d, outside R0-R30", in.Name, dest.Reg)
		}
	}
	word := in.Word
	word = extSet(word, extFieldRn, uint32(zn.Reg))
	word = extSet(word, extFieldPgN, uint32(pg.Reg))
	word = extSet(word, extFieldRd, uint32(dest.Reg))
	return extWordLE(word), nil
}

// encodeCLastScalar fills the conditional last-active-element extract into a
// scalar: ZCLASTA Z9.D, R10, P2, R10 and the width-suffixed SIMD spellings,
// ZCLASTAB Z2.B, V29, P1, V29, the read-modify-write scalar spelled twice
// and encoded once and the governing predicate bare.  The general-register
// Xd row is locked to .D, its size bits baked into the word; the W row
// carries the width over .B, .H and .S, and the SIMD rows bake it with the
// row's lock.
func (in ExtInstr) encodeCLastScalar(ops []ExtOperand, simd bool) ([]byte, error) {
	zm, dn, pg := ops[0], ops[1], ops[2]
	if err := in.zVector(zm, 1); err != nil {
		return nil, err
	}
	dest := func(op ExtOperand, position int) error {
		if simd {
			if op.Kind != ExtVReg {
				return fmt.Errorf("%s: operand %d wants a SIMD register, got %s", in.Name, position, op.Kind)
			}
			if op.Reg < 0 || op.Reg > 31 {
				return fmt.Errorf("%s: operand %d is V%d, outside V0-V31", in.Name, position, op.Reg)
			}
			return nil
		}
		if op.Kind != ExtGReg {
			return fmt.Errorf("%s: operand %d wants a general register, got %s", in.Name, position, op.Kind)
		}
		if op.Reg < 0 || op.Reg > 30 {
			return fmt.Errorf("%s: operand %d is R%d, outside R0-R30", in.Name, position, op.Reg)
		}
		return nil
	}
	if err := dest(dn, 2); err != nil {
		return nil, err
	}
	if err := in.predicateOperand(pg, 3, 0, 7, ExtArrNone); err != nil {
		return nil, err
	}
	if pg.Arr != ExtArrNone || pg.Qual != ExtQualNone {
		return nil, fmt.Errorf("%s: operand 3 takes no suffix, got %s%s", in.Name, pg.Arr, pg.Qual)
	}
	if err := dest(ops[3], 4); err != nil {
		return nil, err
	}
	letter := "R"
	if simd {
		letter = "V"
	}
	if ops[3].Reg != dn.Reg {
		return nil, fmt.Errorf("%s: operands 2 and 4 are the same register %sdn, got %s%d and %s%d",
			in.Name, letter, letter, dn.Reg, letter, ops[3].Reg)
	}
	size, err := in.zSize(zm.Arr)
	if err != nil {
		return nil, err
	}
	word := in.Word
	word = extSet(word, extFieldRn, uint32(zm.Reg))
	word = extSet(word, extFieldPgN, uint32(pg.Reg))
	word = extSet(word, extFieldRd, uint32(dn.Reg))
	// The size field is written even when it encodes zero, so the
	// template's own bits can never leak into the operand: the .B W row
	// would otherwise keep whatever the template carried.
	word = extSet(word, in.Size, size)
	return extWordLE(word), nil
}

// encodeInsertScalar fills the scalar insertions: the SIMD-sourced B, H, S
// and D spellings and the W general-register one, Vd or Rd then Zd.T.  Each
// SIMD row is mnemonic-bound to its width and locks the arrangement, its
// size bits baked into the template, so a suffix off the row's width is
// refused rather than re-encoding a neighbouring instruction.
func (in ExtInstr) encodeInsertScalar(ops []ExtOperand, simd bool) ([]byte, error) {
	src, zd := ops[0], ops[1]
	if simd {
		if src.Kind != ExtVReg {
			return nil, fmt.Errorf("%s: operand 1 wants a SIMD register, got %s", in.Name, src.Kind)
		}
		if src.Reg < 0 || src.Reg > 31 {
			return nil, fmt.Errorf("%s: operand 1 is V%d, outside V0-V31", in.Name, src.Reg)
		}
	} else {
		if src.Kind != ExtGReg {
			return nil, fmt.Errorf("%s: operand 1 wants a general register, got %s", in.Name, src.Kind)
		}
		if src.Reg < 0 || src.Reg > 30 {
			return nil, fmt.Errorf("%s: operand 1 is R%d, outside R0-R30", in.Name, src.Reg)
		}
	}
	if err := in.zVector(zd, 2); err != nil {
		return nil, err
	}
	size, err := in.zSize(zd.Arr)
	if err != nil {
		return nil, err
	}
	word := in.Word
	word = extSet(word, extFieldRn, uint32(src.Reg))
	word = extSet(word, extFieldRd, uint32(zd.Reg))
	// The size field is written even where the row locks its arrangement
	// and the field is zero-width, so no template bit can leak through.
	word = extSet(word, in.Size, size)
	return extWordLE(word), nil
}

// encodeIndexVec fills the element-index construction: two general registers
// or signed five-bit immediates in the toolchain's -16..15, then the
// destination vector.  A class bit per slot names whether it takes a register
// (set) or an immediate (clear); a negative value rides the field as its
// two's complement, the way the toolchain lays it down.
func (in ExtInstr) encodeIndexVec(ops []ExtOperand) ([]byte, error) {
	rm, rn, zd := ops[0], ops[1], ops[2]
	if err := in.zVector(zd, 3); err != nil {
		return nil, err
	}
	size, err := in.zSize(zd.Arr)
	if err != nil {
		return nil, err
	}
	word := in.Word
	for i, op := range []ExtOperand{rm, rn} {
		regSlot := word&(uint32(0x800)>>i) != 0
		if op.Kind == ExtGReg && regSlot {
			if op.Reg < 0 || op.Reg > 30 {
				return nil, fmt.Errorf("%s: operand %d is R%d, outside R0-R30", in.Name, i+1, op.Reg)
			}
			word = extSet(word, indexField(i), uint32(op.Reg))
		} else if op.Kind == ExtImm && !regSlot {
			if op.Imm < -16 || op.Imm > 15 {
				return nil, fmt.Errorf("%s: operand %d immediate %d is outside the signed range -16..15",
					in.Name, i+1, op.Imm)
			}
			word = extSet(word, indexField(i), uint32(op.Imm))
		} else if regSlot {
			return nil, fmt.Errorf("%s: operand %d wants a general register, got %s", in.Name, i+1, op.Kind)
		} else {
			return nil, fmt.Errorf("%s: operand %d wants an immediate, got %s", in.Name, i+1, op.Kind)
		}
	}
	word = extSet(word, extFieldRd, uint32(zd.Reg))
	if size != 0 {
		word = extSet(word, in.Size, size)
	}
	return extWordLE(word), nil
}

// indexField names the source slot an index construction fills: the first
// source the second-source slot, the second the first-source slot.
func indexField(i int) ExtField {
	if i == 0 {
		return extFieldRm
	}
	return extFieldRn
}

// encodeWhileList fills the two-destination while comparison: Rm, Rn, the
// consecutive predicate pair [Pd.T, Pd+1.T] over an even Pd, whose pair
// index rides bits 3..1 of the destination slot while the class bits at 4
// and 0 stay the row's own.
func (in ExtInstr) encodeWhileList(ops []ExtOperand) ([]byte, error) {
	rm, rn, pd := ops[0], ops[1], ops[2]
	for i, op := range []ExtOperand{rm, rn} {
		if op.Kind != ExtGReg {
			return nil, fmt.Errorf("%s: operand %d wants a general register, got %s",
				in.Name, i+1, op.Kind)
		}
		if op.Reg < 0 || op.Reg > 30 {
			return nil, fmt.Errorf("%s: operand %d is R%d, outside R0-R30",
				in.Name, i+1, op.Reg)
		}
	}
	if pd.Kind != ExtPReg {
		return nil, fmt.Errorf("%s: operand 3 wants a predicate register, got %s", in.Name, pd.Kind)
	}
	if pd.Reg < 0 || pd.Reg > 15 {
		return nil, fmt.Errorf("%s: operand 3 is P%d, outside P0-P15", in.Name, pd.Reg)
	}
	if pd.Qual != ExtQualNone {
		return nil, fmt.Errorf("%s: operand 3 takes no qualifier, got %q", in.Name, pd.Qual)
	}
	if pd.List != 2 {
		return nil, fmt.Errorf("%s: operand 3 wants the two-predicate list [Pd.%s, Pd+1.%s]",
			in.Name, pd.Arr, pd.Arr)
	}
	// The pair base is even: an odd Pd would land on the class's own bit 0
	// and fold two different pairs onto one word, so the class refuses it,
	// exactly as the toolchain does.
	if pd.Reg%2 != 0 {
		return nil, fmt.Errorf("%s: the predicate pair wants an even first register, got [P%d.%s, P%d.%s]",
			in.Name, pd.Reg, pd.Arr, pd.Reg+1, pd.Arr)
	}
	size, ok := pd.Arr.sizeBits()
	if !ok {
		return nil, fmt.Errorf("%s: arrangement %s has no size encoding in this class",
			in.Name, pd.Arr)
	}
	word := in.Word
	word = extSet(word, extFieldRm, uint32(rm.Reg))
	word = extSet(word, extFieldPn, uint32(rn.Reg))
	word = extSet(word, extFieldPdPair, uint32(pd.Reg)>>1)
	word = extSet(word, ExtField{4, 1}, 1)
	word = extSet(word, in.Size, size)
	return extWordLE(word), nil
}

// encodeWhileVL fills the vector-length-multiplied while comparison: the VL
// multiplier, Rm, Rn and the predicate-as-counter destination PN8-PN15 the
// loop counter writes.
func (in ExtInstr) encodeWhileVL(ops []ExtOperand) ([]byte, error) {
	vl, rm, rn, pn := ops[0], ops[1], ops[2], ops[3]
	if vl.Kind != ExtImm {
		return nil, fmt.Errorf("%s: operand 1 wants a VL multiplier, got %s", in.Name, vl.Kind)
	}
	if vl.Imm != 4 {
		return nil, fmt.Errorf("%s: the multiplier is VLx%d, want VLx4", in.Name, vl.Imm)
	}
	for i, op := range []ExtOperand{rm, rn} {
		if op.Kind != ExtGReg {
			return nil, fmt.Errorf("%s: operand %d wants a general register, got %s",
				in.Name, i+2, op.Kind)
		}
		if op.Reg < 0 || op.Reg > 30 {
			return nil, fmt.Errorf("%s: operand %d is R%d, outside R0-R30",
				in.Name, i+2, op.Reg)
		}
	}
	if pn.Kind != ExtPNReg {
		return nil, fmt.Errorf("%s: operand 4 wants a predicate-as-counter register, got %s",
			in.Name, pn.Kind)
	}
	if pn.Reg < 8 || pn.Reg > 15 {
		return nil, fmt.Errorf("%s: operand 4 is PN%d, outside PN8-PN15", in.Name, pn.Reg)
	}
	if pn.Qual != ExtQualNone {
		return nil, fmt.Errorf("%s: operand 4 takes no qualifier, got %q", in.Name, pn.Qual)
	}
	size, ok := pn.Arr.sizeBits()
	if !ok {
		return nil, fmt.Errorf("%s: arrangement %s has no size encoding in this class",
			in.Name, pn.Arr)
	}
	word := in.Word
	word = extSet(word, extFieldRm, uint32(rm.Reg))
	word = extSet(word, extFieldPn, uint32(rn.Reg))
	// The counter destination rides the destination slot's low three bits
	// as reg-8; the row's own op bit 3 completes the PN8-PN15 numbering
	// the class spells.
	word = extSet(word, extFieldPdLow3, uint32(pn.Reg-8))
	word = extSet(word, ExtField{4, 1}, 1)
	word = extSet(word, in.Size, size)
	return extWordLE(word), nil
}

// encodePMov fills the whole-predicate move between a vector's low bits and a
// predicate: the bare vector register spelled without an arrangement, the
// predicate carrying it, the row naming the direction.
func (in ExtInstr) encodePMov(ops []ExtOperand) ([]byte, error) {
	z, p := ops[0], ops[1]
	if in.Word&0x10000 != 0 {
		z, p = ops[1], ops[0]
	}
	if z.Kind != ExtZReg {
		return nil, fmt.Errorf("%s: the vector operand wants a scalable vector register, got %s",
			in.Name, z.Kind)
	}
	if z.Reg < 0 || z.Reg > 31 {
		return nil, fmt.Errorf("%s: the vector operand is Z%d, outside Z0-Z31", in.Name, z.Reg)
	}
	if z.Arr != ExtArrNone || z.HasLane {
		return nil, fmt.Errorf("%s: the vector operand carries no suffix, got %s", in.Name, z.Arr)
	}
	if err := in.predicateOperand(p, 2, 0, 15, ExtArrB); err != nil {
		return nil, err
	}
	if p.Qual != ExtQualNone {
		return nil, fmt.Errorf("%s: the predicate operand takes no qualifier, got %q", in.Name, p.Qual)
	}
	word := in.Word
	word = extSet(word, extFieldPn, uint32(ops[0].Reg))
	word = extSet(word, extFieldRd, uint32(ops[1].Reg))
	return extWordLE(word), nil
}

// --- the SVE2.2 predicate and vector tails: PMOV indexed, ZADR, the table
// lookup wall, the splices, the multi-vector AES rounds, the VL-multiplied
// count and the predicate spills --------------------------------------------
//
// The field layouts below are pinned by two independent generations from
// Arm's official ISA description: the toolchain's encoding table
// (inst_gen.go, its fixedBits and its per-field encoder functions) and the
// generated corpus arm64sveenc.s, whose comment bytes the golden tests pin
// word for word.  The corpus rows cover one or two spellings per class; the
// remaining field placements (a .H or .D twin's index split, a second row's
// multiplier bit) follow the encoding table's own functions, which the
// covered rows cross-check.

// pmovIndexRange returns the index range and the index encoding of one
// indexed predicate-move row: .H one bit at 17 (0..1), .S two bits at 18..17
// (0..3), .D three bits split low two at 18..17 and the top at 22 (0..7),
// the layouts the toolchain's I1/I2/I3h:I3l encoders spell.
func pmovIndexBits(arr ExtArrangement, index int) (uint32, error) {
	switch arr {
	case ExtArrH:
		if index < 0 || index > 1 {
			return 0, fmt.Errorf("index %d, want 0..1", index)
		}
		return uint32(index) << 17, nil
	case ExtArrS:
		if index < 0 || index > 3 {
			return 0, fmt.Errorf("index %d, want 0..3", index)
		}
		return uint32(index) << 17, nil
	case ExtArrD:
		if index < 0 || index > 7 {
			return 0, fmt.Errorf("index %d, want 0..7", index)
		}
		return uint32(index&3)<<17 | uint32(index>>2)<<22, nil
	default:
		return 0, fmt.Errorf("arrangement %s, want .H, .S or .D", arr)
	}
}

// encodePMovIndexed fills the indexed predicate move: the vector's indexed
// slice and the predicate exchange their contents, the row naming the
// direction and the arrangement (bit 16 of the word, the whole-predicate
// form's own direction bit).
func (in ExtInstr) encodePMovIndexed(ops []ExtOperand) ([]byte, error) {
	z, p := ops[0], ops[1]
	if in.Word&0x10000 != 0 {
		z, p = ops[1], ops[0]
	}
	if z.Kind != ExtZReg {
		return nil, fmt.Errorf("%s: the vector operand wants a scalable vector register, got %s",
			in.Name, z.Kind)
	}
	if z.Reg < 0 || z.Reg > 31 {
		return nil, fmt.Errorf("%s: the vector operand is Z%d, outside Z0-Z31", in.Name, z.Reg)
	}
	if z.Arr != ExtArrNone {
		return nil, fmt.Errorf("%s: the vector operand carries no suffix, got %s", in.Name, z.Arr)
	}
	if !z.HasLane {
		return nil, fmt.Errorf("%s: the vector operand wants its slice index, Zn[imm]", in.Name)
	}
	if err := in.predicateOperand(p, 2, 0, 15, in.Arr); err != nil {
		return nil, err
	}
	if p.Qual != ExtQualNone {
		return nil, fmt.Errorf("%s: the predicate operand takes no qualifier, got %q", in.Name, p.Qual)
	}
	idx, err := pmovIndexBits(in.Arr, z.Lane)
	if err != nil {
		return nil, fmt.Errorf("%s: the vector operand carries %s", in.Name, err)
	}
	word := in.Word
	word = extSet(word, extFieldPn, uint32(ops[0].Reg))
	word = extSet(word, extFieldRd, uint32(ops[1].Reg))
	word |= idx
	return extWordLE(word), nil
}

// encodeZAdr fills the SVE2.2 vector-plus-vector address: the base and the
// offset vectors under one arrangement (.D on the extended rows), the
// extension the row's own ZAdrExt names and, on the plain row, the element
// size riding bit 22, the optional shift amount the imm3 field at bits
// 12..10.
func (in ExtInstr) encodeZAdr(ops []ExtOperand) ([]byte, error) {
	mem, zd := ops[0], ops[1]
	if mem.Kind != ExtSveMem {
		return nil, fmt.Errorf("%s: operand 1 wants an SVE memory operand, got %s", in.Name, mem.Kind)
	}
	if !mem.BaseVec {
		return nil, fmt.Errorf("%s: operand 1 wants a vector base, (Zn.T{, UXTW or SXTW}{<<n})(Zm.T)", in.Name)
	}
	if !mem.OffVec {
		return nil, fmt.Errorf("%s: operand 1 wants a vector offset in the second parenthesis, (Zn.T)(Zm.T)", in.Name)
	}
	// The row's ZAdrExt names its identity: the UXTW and SXTW rows are
	// .D-locked, the plain row takes either element size, whose bit 22 the
	// base's arrangement fills.
	switch in.ZAdrExt {
	case 1:
		if mem.Extend != 1 {
			return nil, fmt.Errorf("%s: this row wants the UXTW extension on the base, (Zn.D.UXTW{<<n})(Zm.D)", in.Name)
		}
	case 2:
		if mem.Extend != 2 {
			return nil, fmt.Errorf("%s: this row wants the SXTW extension on the base, (Zn.D.SXTW{<<n})(Zm.D)", in.Name)
		}
	default:
		if mem.Extend != 0 {
			return nil, fmt.Errorf("%s: this row takes no extension on the base, (Zn.T{<<n})(Zm.T)", in.Name)
		}
	}
	if in.ZAdrExt != 0 && mem.Arr != ExtArrD {
		return nil, fmt.Errorf("%s: the extended rows carry .D bases, got %s", in.Name, mem.Arr)
	}
	if in.ZAdrExt == 0 && mem.Arr != ExtArrS && mem.Arr != ExtArrD {
		return nil, fmt.Errorf("%s: the base arrangement is .S or .D, got %s", in.Name, mem.Arr)
	}
	if mem.OffArr != mem.Arr {
		return nil, fmt.Errorf("%s: the offset vector carries %s, want %s", in.Name, mem.OffArr, mem.Arr)
	}
	if mem.Reg < 0 || mem.Reg > 31 {
		return nil, fmt.Errorf("%s: operand 1's base is Z%d, outside Z0-Z31", in.Name, mem.Reg)
	}
	if mem.Off < 0 || mem.Off > 31 {
		return nil, fmt.Errorf("%s: operand 1's offset is Z%d, outside Z0-Z31", in.Name, mem.Off)
	}
	if mem.Shift < 0 || mem.Shift > 3 {
		return nil, fmt.Errorf("%s: operand 1's shift %d is outside the range 0..3", in.Name, mem.Shift)
	}
	if zd.Kind != ExtZReg {
		return nil, fmt.Errorf("%s: operand 2 wants a scalable vector register, got %s", in.Name, zd.Kind)
	}
	if zd.Reg < 0 || zd.Reg > 31 {
		return nil, fmt.Errorf("%s: operand 2 is Z%d, outside Z0-Z31", in.Name, zd.Reg)
	}
	if zd.HasLane {
		return nil, fmt.Errorf("%s: operand 2 carries the lane index %d, which this form does not take",
			in.Name, zd.Lane)
	}
	if zd.Arr != mem.Arr {
		return nil, fmt.Errorf("%s: operand 2 carries arrangement %s, want %s", in.Name, zd.Arr, mem.Arr)
	}
	word := in.Word
	word = extSet(word, extFieldRm, uint32(mem.Reg))
	word = extSet(word, extFieldRn, uint32(mem.Off))
	word = extSet(word, ExtField{10, 3}, uint32(mem.Shift))
	word = extSet(word, extFieldRd, uint32(zd.Reg))
	if in.ZAdrExt == 0 && mem.Arr == ExtArrD {
		word |= 1 << 22
	}
	return extWordLE(word), nil
}

// tableList validates the bracketed table of the lookup classes and returns
// its first register: the count and the arrangement the caller names (one
// register, or two consecutive on the pair rows), the row locking one
// arrangement or the class sharing it across its operands.
func (in ExtInstr) tableList(op ExtOperand, position, want int, arr ExtArrangement) (int, error) {
	if op.Kind != ExtZReg {
		return 0, fmt.Errorf("%s: operand %d wants a scalable vector register, got %s",
			in.Name, position, op.Kind)
	}
	if op.List != want {
		table := "one-register"
		if want == 2 {
			table = "two-register"
		}
		return 0, fmt.Errorf("%s: operand %d wants a %s table, got %d registers",
			in.Name, position, table, op.List)
	}
	if op.Reg < 0 || op.Reg > 31 {
		return 0, fmt.Errorf("%s: operand %d is Z%d, outside Z0-Z31", in.Name, position, op.Reg)
	}
	if op.HasLane {
		return 0, fmt.Errorf("%s: operand %d carries the lane index %d, which this form does not take",
			in.Name, position, op.Lane)
	}
	if op.Arr != arr {
		return 0, fmt.Errorf("%s: operand %d carries arrangement %s, want %s",
			in.Name, position, op.Arr, arr)
	}
	return op.Reg, nil
}

// encodeZLuti fills the SVE2.2 table lookup: the bare indexed source picks
// the table bytes.  The index layout is the row's own: ZLUTI2 .B two bits at
// 23..22, ZLUTI2 .H three bits split 22 and 12, ZLUTI4 .B one bit at 23,
// ZLUTI4 .H two bits at 23..22, ZLUTI6 (the SVE2.3 wave) one bit at 23 over
// the pair table.
func (in ExtInstr) encodeZLuti(ops []ExtOperand) ([]byte, error) {
	zm, table, zd := ops[0], ops[1], ops[2]
	if zm.Kind != ExtZReg {
		return nil, fmt.Errorf("%s: operand 1 wants a scalable vector register, got %s", in.Name, zm.Kind)
	}
	if zm.Reg < 0 || zm.Reg > 31 {
		return nil, fmt.Errorf("%s: operand 1 is Z%d, outside Z0-Z31", in.Name, zm.Reg)
	}
	if zm.Arr != ExtArrNone {
		return nil, fmt.Errorf("%s: operand 1 carries no arrangement suffix, got %s", in.Name, zm.Arr)
	}
	if !zm.HasLane {
		return nil, fmt.Errorf("%s: operand 1 wants its lane index, Zm[imm]", in.Name)
	}
	want := 0
	if (in.Name == "ZLUTI4" && in.Arr == ExtArrH && in.Word&0x800 == 0) || in.Name == "ZLUTI6" {
		want = 2
	}
	zn, err := in.tableList(table, 2, want, in.Arr)
	if err != nil {
		return nil, err
	}
	if err := in.zVector(zd, 3); err != nil {
		return nil, err
	}
	var idx uint32
	switch {
	case in.Name == "ZLUTI6":
		if zm.Lane < 0 || zm.Lane > 1 {
			return nil, fmt.Errorf("%s: operand 1's lane index %d is outside the range 0..1", in.Name, zm.Lane)
		}
		idx = uint32(zm.Lane) << 23
	case in.Name == "ZLUTI2" && in.Arr == ExtArrB:
		if zm.Lane < 0 || zm.Lane > 3 {
			return nil, fmt.Errorf("%s: operand 1's lane index %d is outside the range 0..3", in.Name, zm.Lane)
		}
		idx = uint32(zm.Lane) << 22
	case in.Name == "ZLUTI2":
		if zm.Lane < 0 || zm.Lane > 7 {
			return nil, fmt.Errorf("%s: operand 1's lane index %d is outside the range 0..7", in.Name, zm.Lane)
		}
		idx = uint32(zm.Lane&1)<<12 | uint32(zm.Lane>>1)<<22
	case in.Arr == ExtArrB:
		if zm.Lane < 0 || zm.Lane > 1 {
			return nil, fmt.Errorf("%s: operand 1's lane index %d is outside the range 0..1", in.Name, zm.Lane)
		}
		idx = uint32(zm.Lane) << 23
	default:
		if zm.Lane < 0 || zm.Lane > 3 {
			return nil, fmt.Errorf("%s: operand 1's lane index %d is outside the range 0..3", in.Name, zm.Lane)
		}
		idx = uint32(zm.Lane) << 22
	}
	word := in.Word
	word = extSet(word, extFieldRm, uint32(zm.Reg))
	word = extSet(word, extFieldRn, uint32(zn))
	word = extSet(word, extFieldRd, uint32(zd.Reg))
	word |= idx
	return extWordLE(word), nil
}

// encodeZTbl fills the SVE2.2 table extract: the first source indexes the
// table, the shared arrangement feeding bits 23..22.  The row's word names
// the table count (bit 12 separates the two-register pair row from the
// single-register ones).
func (in ExtInstr) encodeZTbl(ops []ExtOperand) ([]byte, error) {
	zm, table, zd := ops[0], ops[1], ops[2]
	if err := in.zVector(zm, 1); err != nil {
		return nil, err
	}
	if err := in.zVector(zd, 3); err != nil {
		return nil, err
	}
	size, err := in.sharedSize(zm.Arr, zd.Arr)
	if err != nil {
		return nil, err
	}
	want := 0
	if in.Word&0x1000 == 0 {
		want = 2
	}
	zn, err := in.tableList(table, 2, want, zm.Arr)
	if err != nil {
		return nil, err
	}
	word := in.Word
	word = extSet(word, extFieldRm, uint32(zm.Reg))
	word = extSet(word, extFieldRn, uint32(zn))
	word = extSet(word, extFieldRd, uint32(zd.Reg))
	word = extSet(word, in.Size, size)
	return extWordLE(word), nil
}

// encodeZSpliceRead fills the SVE2.2 splice with the destination read back:
// Zm.T, Zdn.T, Pv (bare), Zdn.T, operands 2 and 4 naming the same register.
func (in ExtInstr) encodeZSpliceRead(ops []ExtOperand) ([]byte, error) {
	zm, zdn, pv, zdn2 := ops[0], ops[1], ops[2], ops[3]
	if err := in.zVector(zm, 1); err != nil {
		return nil, err
	}
	if err := in.zVector(zdn, 2); err != nil {
		return nil, err
	}
	if err := in.zGov(pv, 3); err != nil {
		return nil, err
	}
	if err := in.zVector(zdn2, 4); err != nil {
		return nil, err
	}
	if zdn2.Reg != zdn.Reg {
		return nil, fmt.Errorf("%s: operands 2 and 4 name the same register, got Z%d and Z%d",
			in.Name, zdn.Reg, zdn2.Reg)
	}
	size, err := in.sharedSize(zm.Arr, zdn.Arr)
	if err != nil {
		return nil, err
	}
	word := in.Word
	word = extSet(word, extFieldRn, uint32(zm.Reg))
	word = extSet(word, extFieldPgW, uint32(pv.Reg))
	word = extSet(word, extFieldRd, uint32(zdn.Reg))
	word = extSet(word, in.Size, size)
	return extWordLE(word), nil
}

// encodeZSpliceList fills the SVE2.2 splice over a register pair: the
// two-register list, the bare select predicate, the destination, the shared
// arrangement feeding bits 23..22.
func (in ExtInstr) encodeZSpliceList(ops []ExtOperand) ([]byte, error) {
	list, pv, zd := ops[0], ops[1], ops[2]
	if err := in.zVector(zd, 3); err != nil {
		return nil, err
	}
	if err := in.zGov(pv, 2); err != nil {
		return nil, err
	}
	if list.Kind != ExtZReg {
		return nil, fmt.Errorf("%s: operand 1 wants a scalable vector register, got %s", in.Name, list.Kind)
	}
	if list.List != 2 {
		return nil, fmt.Errorf("%s: operand 1 wants the two-register list [Zn1.T, Zn2.T], got %d registers",
			in.Name, list.List)
	}
	if list.Reg < 0 || list.Reg > 30 {
		return nil, fmt.Errorf("%s: operand 1's list starts at Z%d, whose successor sits outside Z0-Z31",
			in.Name, list.Reg)
	}
	if list.HasLane {
		return nil, fmt.Errorf("%s: operand 1 carries the lane index %d, which this form does not take",
			in.Name, list.Lane)
	}
	if list.Arr != zd.Arr {
		return nil, fmt.Errorf("%s: operand 1 carries arrangement %s, want %s", in.Name, list.Arr, zd.Arr)
	}
	size, err := in.sharedSize(list.Arr, zd.Arr)
	if err != nil {
		return nil, err
	}
	word := in.Word
	word = extSet(word, extFieldRn, uint32(list.Reg))
	word = extSet(word, extFieldPgW, uint32(pv.Reg))
	word = extSet(word, extFieldRd, uint32(zd.Reg))
	word = extSet(word, in.Size, size)
	return extWordLE(word), nil
}

// encodeZAesMulti fills the SVE2.2 multi-vector AES round: the indexed
// quadword key, the two- or four-register range list spelled twice and
// encoded once, the count and the alignment the list length demands.
func (in ExtInstr) encodeZAesMulti(ops []ExtOperand) ([]byte, error) {
	zm, group, group2 := ops[0], ops[1], ops[2]
	if zm.Kind != ExtZReg {
		return nil, fmt.Errorf("%s: operand 1 wants a scalable vector register, got %s", in.Name, zm.Kind)
	}
	if zm.Reg < 0 || zm.Reg > 31 {
		return nil, fmt.Errorf("%s: operand 1 is Z%d, outside Z0-Z31", in.Name, zm.Reg)
	}
	if zm.Arr != ExtArrQ {
		return nil, fmt.Errorf("%s: operand 1 carries arrangement %s, want .Q", in.Name, zm.Arr)
	}
	if !zm.HasLane {
		return nil, fmt.Errorf("%s: operand 1 wants its quadword index, Zm.Q[imm]", in.Name)
	}
	if zm.Lane < 0 || zm.Lane > 3 {
		return nil, fmt.Errorf("%s: operand 1's quadword index %d is outside the range 0..3", in.Name, zm.Lane)
	}
	// The row's word names the group count: bit 18 separates the
	// four-register words from the two-register ones, the class's own bit,
	// not the bit 15 the load and store family uses.
	want := 2
	if in.Word&0x40000 != 0 {
		want = 4
	}
	first, err := in.aesGroupList(group, 2, want)
	if err != nil {
		return nil, err
	}
	again, err := in.aesGroupList(group2, 3, want)
	if err != nil {
		return nil, err
	}
	if again != first {
		return nil, fmt.Errorf("%s: operands 2 and 3 name the same register list, got Z%d and Z%d",
			in.Name, first, again)
	}
	word := in.Word
	word = extSet(word, extFieldRn, uint32(zm.Reg))
	word = extSet(word, ExtField{19, 2}, uint32(zm.Lane))
	word = sveMultiZt(word, first, want)
	return extWordLE(word), nil
}

// aesGroupList validates one spelled copy of the multi-vector AES register
// group and returns its first register: the count the row names, the
// alignment the count demands, the arrangement the row locks.
func (in ExtInstr) aesGroupList(op ExtOperand, position, want int) (int, error) {
	if op.Kind != ExtZReg {
		return 0, fmt.Errorf("%s: operand %d wants a scalable vector register, got %s",
			in.Name, position, op.Kind)
	}
	if op.List != want {
		return 0, fmt.Errorf("%s: operand %d wants a %d register range list, got %d registers",
			in.Name, position, want, op.List)
	}
	if op.Reg < 0 || op.Reg > 31 {
		return 0, fmt.Errorf("%s: operand %d is Z%d, outside Z0-Z31", in.Name, position, op.Reg)
	}
	if op.Reg%want != 0 {
		return 0, fmt.Errorf("%s: operand %d's list starts at Z%d, not aligned to %d",
			in.Name, position, op.Reg, want)
	}
	if op.Arr != in.Arr {
		return 0, fmt.Errorf("%s: operand %d carries arrangement %s, want %s",
			in.Name, position, op.Arr, in.Arr)
	}
	return op.Reg, nil
}

// encodeCountPnVL fills the SVE2.2 vector-length-multiplied predicate count:
// the multiplier, the counter predicate read out of the whole bank PN0-PN15
// (whose own number the four-bit slot at bits 8..5 carries, the template's
// bit 9 above it marking the predicate-as-counter reading), the destination
// register.
func (in ExtInstr) encodeCountPnVL(ops []ExtOperand) ([]byte, error) {
	vl, pn, rd := ops[0], ops[1], ops[2]
	if vl.Kind != ExtImm {
		return nil, fmt.Errorf("%s: operand 1 wants a VL multiplier, got %s", in.Name, vl.Kind)
	}
	if vl.Imm != 2 {
		return nil, fmt.Errorf("%s: the multiplier is VLx%d, want VLx2", in.Name, vl.Imm)
	}
	if pn.Kind != ExtPNReg {
		return nil, fmt.Errorf("%s: operand 2 wants a predicate-as-counter register, got %s", in.Name, pn.Kind)
	}
	if pn.Reg < 0 || pn.Reg > 15 {
		return nil, fmt.Errorf("%s: operand 2 is PN%d, outside PN0-PN15", in.Name, pn.Reg)
	}
	if pn.Qual != ExtQualNone {
		return nil, fmt.Errorf("%s: operand 2 takes no qualifier, got %q", in.Name, pn.Qual)
	}
	if err := in.generalOperand(rd, 3, 1); err != nil {
		return nil, err
	}
	size, ok := pn.Arr.sizeBits()
	if !ok {
		return nil, fmt.Errorf("%s: arrangement %s has no size encoding in this class", in.Name, pn.Arr)
	}
	word := in.Word
	// The counter predicate's own number rides bits 8..5; the template's
	// bit 9 is the class's predicate-as-counter marker that completes the
	// field the toolchain reads back as the full 16+reg.
	word = extSet(word, extFieldPnVL, uint32(pn.Reg))
	word = extSet(word, extFieldRd, uint32(rd.Reg))
	word = extSet(word, in.Size, size)
	return extWordLE(word), nil
}

// encodePredSpill fills the SVE2.2 predicate spill: a scalar base (R0-R30,
// RSP in its own spelling) with a VL-scaled signed nine-bit multiplier, split
// low three bits at 12..10 and high six at 21..16, and the predicate in the
// destination slot.  The load spells the memory operand first, the store the
// predicate first.
func (in ExtInstr) encodePredSpill(ops []ExtOperand, load bool) ([]byte, error) {
	mem, pt := ops[0], ops[1]
	if !load {
		mem, pt = ops[1], ops[0]
	}
	if pt.Kind != ExtPReg {
		return nil, fmt.Errorf("%s: the predicate operand wants a predicate register, got %s", in.Name, pt.Kind)
	}
	if pt.Reg < 0 || pt.Reg > 15 {
		return nil, fmt.Errorf("%s: the predicate operand is P%d, outside P0-P15", in.Name, pt.Reg)
	}
	if pt.Arr != ExtArrNone {
		return nil, fmt.Errorf("%s: the predicate operand carries no arrangement suffix, got %s", in.Name, pt.Arr)
	}
	if pt.Qual != ExtQualNone {
		return nil, fmt.Errorf("%s: the predicate operand takes no qualifier, got %q", in.Name, pt.Qual)
	}
	if mem.Kind != ExtSveMem {
		return nil, fmt.Errorf("%s: the memory operand wants an SVE memory operand, got %s", in.Name, mem.Kind)
	}
	if mem.BaseVec || mem.OffVec || mem.Extend != 0 || mem.Shift != 0 || mem.Reg != 0 || mem.Arr != ExtArrNone {
		return nil, fmt.Errorf("%s: the memory operand wants a scalar base with a VL-scaled offset, (±VL*n)(Rn|SP)", in.Name)
	}
	if mem.Off < 0 {
		return nil, fmt.Errorf("%s: the memory operand wants the base register, (±VL*n)(Rn|SP)", in.Name)
	}
	base := mem.Off
	if mem.Reg31 == 0 && (mem.Off < 0 || mem.Off > 30) || mem.Reg31 > 2 {
		return nil, fmt.Errorf("%s: the memory operand's base is outside R0-R30, with ZR or RSP allowed", in.Name)
	}
	if mem.Reg31 != 0 {
		base = 31
	}
	if mem.Imm < -256 || mem.Imm > 255 {
		return nil, fmt.Errorf("%s: the memory operand's VL multiplier %d is outside the range -256..255",
			in.Name, mem.Imm)
	}
	val := uint32(mem.Imm) & 0x1FF
	word := in.Word
	word = extSet(word, extFieldRn, uint32(base))
	word = extSet(word, ExtField{10, 3}, val&7)
	word = extSet(word, ExtField{16, 6}, val>>3)
	word = extSet(word, extFieldRd, uint32(pt.Reg))
	return extWordLE(word), nil
}

// encodeVecSpill fills the SVE whole-vector register read and write, the
// ZLDR and ZSTR of one full vector through a scalar base (R0-R30, RSP in its
// own spelling) with the same VL-scaled signed nine-bit multiplier the
// predicate spills carry, split low three bits at 12..10 and high six at
// 21..16.  The bare vector rides the destination slot; the load spells the
// memory operand first, the store the vector first.
func (in ExtInstr) encodeVecSpill(ops []ExtOperand, load bool) ([]byte, error) {
	mem, zt := ops[0], ops[1]
	if !load {
		mem, zt = ops[1], ops[0]
	}
	if zt.Kind != ExtZReg {
		return nil, fmt.Errorf("%s: the vector operand wants a scalable vector register, got %s", in.Name, zt.Kind)
	}
	if zt.Reg < 0 || zt.Reg > 31 {
		return nil, fmt.Errorf("%s: the vector operand is Z%d, outside Z0-Z31", in.Name, zt.Reg)
	}
	if zt.Arr != ExtArrNone {
		return nil, fmt.Errorf("%s: the vector operand carries no arrangement suffix, got %s", in.Name, zt.Arr)
	}
	if zt.Qual != ExtQualNone {
		return nil, fmt.Errorf("%s: the vector operand takes no qualifier, got %q", in.Name, zt.Qual)
	}
	if zt.HasLane {
		return nil, fmt.Errorf("%s: the vector operand carries the lane index %d, which this form does not take",
			in.Name, zt.Lane)
	}
	if zt.List != 0 {
		return nil, fmt.Errorf("%s: the vector operand carries a %d register list, which this form does not take",
			in.Name, zt.List)
	}
	if mem.Kind != ExtSveMem {
		return nil, fmt.Errorf("%s: the memory operand wants an SVE memory operand, got %s", in.Name, mem.Kind)
	}
	if mem.BaseVec || mem.OffVec || mem.Extend != 0 || mem.Shift != 0 || mem.Reg != 0 || mem.Arr != ExtArrNone {
		return nil, fmt.Errorf("%s: the memory operand wants a scalar base with a VL-scaled offset, (±VL*n)(Rn|SP)", in.Name)
	}
	if mem.Off < 0 {
		return nil, fmt.Errorf("%s: the memory operand wants the base register, (±VL*n)(Rn|SP)", in.Name)
	}
	base := mem.Off
	if mem.Reg31 == 0 && (mem.Off < 0 || mem.Off > 30) || mem.Reg31 > 2 {
		return nil, fmt.Errorf("%s: the memory operand's base is outside R0-R30, with ZR or RSP allowed", in.Name)
	}
	if mem.Reg31 != 0 {
		base = 31
	}
	if mem.Imm < -256 || mem.Imm > 255 {
		return nil, fmt.Errorf("%s: the memory operand's VL multiplier %d is outside the range -256..255",
			in.Name, mem.Imm)
	}
	val := uint32(mem.Imm) & 0x1FF
	word := in.Word
	word = extSet(word, extFieldRn, uint32(base))
	word = extSet(word, ExtField{10, 3}, val&7)
	word = extSet(word, ExtField{16, 6}, val>>3)
	word = extSet(word, extFieldRd, uint32(zt.Reg))
	return extWordLE(word), nil
}

// encodeZPairMul fills the SVE2.1 polynomial multiply over a register pair,
// ZPMULL Z13.D, Z21.D, [Z22.Q-Z23.Q]: the two .D sources fill the second-
// and first-source slots, the even-aligned .Q pair's first register the
// destination slot, the row's word carrying the accumulate bit that separates
// ZPMLAL from ZPMULL.
func (in ExtInstr) encodeZPairMul(ops []ExtOperand) ([]byte, error) {
	zm, zn, pair := ops[0], ops[1], ops[2]
	if err := in.zVector(zm, 1); err != nil {
		return nil, err
	}
	if err := in.zVector(zn, 2); err != nil {
		return nil, err
	}
	if pair.Kind != ExtZReg {
		return nil, fmt.Errorf("%s: operand 3 wants a scalable vector register, got %s", in.Name, pair.Kind)
	}
	if pair.List != 2 {
		return nil, fmt.Errorf("%s: operand 3 wants the two-register pair [Zd1.Q-Zd2.Q], got %d registers",
			in.Name, pair.List)
	}
	if pair.Reg < 0 || pair.Reg > 30 {
		return nil, fmt.Errorf("%s: operand 3's pair starts at Z%d, whose successor sits outside Z0-Z31",
			in.Name, pair.Reg)
	}
	if pair.Reg%2 != 0 {
		return nil, fmt.Errorf("%s: operand 3's pair starts at Z%d, not aligned to the pair",
			in.Name, pair.Reg)
	}
	if pair.HasLane {
		return nil, fmt.Errorf("%s: operand 3 carries the lane index %d, which this form does not take",
			in.Name, pair.Lane)
	}
	if pair.Arr != in.Arr2 {
		return nil, fmt.Errorf("%s: operand 3 carries arrangement %s, want %s", in.Name, pair.Arr, in.Arr2)
	}
	word := in.Word
	word = extSet(word, extFieldRm, uint32(zm.Reg))
	word = extSet(word, extFieldRn, uint32(zn.Reg))
	word = extSet(word, extFieldRd, uint32(pair.Reg))
	return extWordLE(word), nil
}

// zDestPair validates the destination operand of a width-pair row: a vector
// under the arrangement the row's second slot locks.
func (in ExtInstr) zDestPair(op ExtOperand, position int) error {
	if op.Kind != ExtZReg {
		return fmt.Errorf("%s: operand %d wants a scalable vector register, got %s",
			in.Name, position, op.Kind)
	}
	if op.Reg < 0 || op.Reg > 31 {
		return fmt.Errorf("%s: operand %d is Z%d, outside Z0-Z31", in.Name, position, op.Reg)
	}
	if op.HasLane {
		return fmt.Errorf("%s: operand %d carries the lane index %d, which this form does not take",
			in.Name, position, op.Lane)
	}
	if op.List != 0 {
		return fmt.Errorf("%s: operand %d carries a %d register list, which this form does not take",
			in.Name, position, op.List)
	}
	if op.Arr != in.Arr2 {
		return fmt.Errorf("%s: operand %d carries arrangement %s, want %s",
			in.Name, position, op.Arr, in.Arr2)
	}
	return nil
}

// encodeLongMul fills the SVE2 BFloat16 lengthened multiply: Za.H, Zn.H,
// Zm.S, the two halfword vectors under the row's Arr and the wide source
// one step above it.
// encodeVLArith fills the vector-length arithmetic: imm, Rn|SP, Rd|SP.
// The signed imm6 counts multiples of the vector length; the register
// slots spell RSP, never a plain R31.
func (in ExtInstr) encodeVLArith(ops []ExtOperand) ([]byte, error) {
	imm, rn, rd := ops[0], ops[1], ops[2]
	if imm.Kind != ExtImm {
		return nil, fmt.Errorf("%s: operand 1 wants an immediate, got %s", in.Name, imm.Kind)
	}
	if imm.Imm < -32 || imm.Imm > 31 {
		return nil, fmt.Errorf("%s: immediate %d is outside the signed 6-bit range -32..31", in.Name, imm.Imm)
	}
	if err := in.generalOperand(rn, 2, 2); err != nil {
		return nil, err
	}
	if err := in.generalOperand(rd, 3, 2); err != nil {
		return nil, err
	}
	word := in.Word
	word = extSet(word, extFieldImm6, uint32(imm.Imm))
	word = extSet(word, extFieldRm, uint32(rn.Reg))
	word = extSet(word, extFieldRd, uint32(rd.Reg))
	return extWordLE(word), nil
}

// encodeVLRead fills the vector-length read: imm, Rd (R0-R30).
func (in ExtInstr) encodeVLRead(ops []ExtOperand) ([]byte, error) {
	imm, rd := ops[0], ops[1]
	if imm.Kind != ExtImm {
		return nil, fmt.Errorf("%s: operand 1 wants an immediate, got %s", in.Name, imm.Kind)
	}
	if imm.Imm < -32 || imm.Imm > 31 {
		return nil, fmt.Errorf("%s: immediate %d is outside the signed 6-bit range -32..31", in.Name, imm.Imm)
	}
	if err := in.generalOperand(rd, 2, 0); err != nil {
		return nil, err
	}
	word := in.Word
	word = extSet(word, extFieldImm6, uint32(imm.Imm))
	word = extSet(word, extFieldRd, uint32(rd.Reg))
	return extWordLE(word), nil
}

// encodeCompare fills the SVE compare forms, the shared-arrangement and
// the wide shape alike: Zm, Zn, Pg/Z, Pd.  The comparison writes the
// zeroing predicate P0-P7; under the wide shape the magnitudes ride the
// double-width vector locked to .D.  Fields: Zm at bits 16..20, Zn in the
// first-source slot, Pg narrow, Pd in the four-bit destination slot.  The
// reversed-condition aliases carry Swap and cross the two vectors into the
// twin's fields, their first operand reaching the first-source slot.
func (in ExtInstr) encodeCompare(ops []ExtOperand) ([]byte, error) {
	zm, zn, pg, pd := ops[0], ops[1], ops[2], ops[3]
	if err := in.zVector(zm, 1); err != nil {
		return nil, err
	}
	if in.Form == ExtFormCompareWide {
		if zm.Arr != ExtArrD {
			return nil, fmt.Errorf("%s: operand 1 carries arrangement %s, want .D", in.Name, zm.Arr)
		}
	}
	if err := in.zVector(zn, 2); err != nil {
		return nil, err
	}
	if in.Form == ExtFormCompare && zn.Arr != zm.Arr {
		return nil, fmt.Errorf("%s: operands 1 and 2 carry arrangements %s and %s, they must match", in.Name, zm.Arr, zn.Arr)
	}
	if in.Form == ExtFormCompareWide {
		if zn.Arr == ExtArrD {
			return nil, fmt.Errorf("%s: operand 2 carries arrangement .D, want .B, .H or .S", in.Name)
		}
	}
	if err := in.predicateOperand(pg, 3, 0, 7, ExtArrNone); err != nil {
		return nil, err
	}
	if pg.Qual != ExtQualZeroing {
		return nil, fmt.Errorf("%s: operand 3 wants the zeroing qualifier, got %q", in.Name, pg.Qual)
	}
	if pd.Kind != ExtPReg {
		return nil, fmt.Errorf("%s: operand 4 wants a predicate register, got %s", in.Name, pd.Kind)
	}
	if pd.Reg < 0 || pd.Reg > 15 {
		return nil, fmt.Errorf("%s: operand 4 is P%d, outside P0-P15", in.Name, pd.Reg)
	}
	// Both shapes write the destination predicate under the arrangement of
	// the compared data: the shared form spells one arrangement through the
	// word, the wide form locks the magnitudes to .D yet the predicate
	// rides the narrower Zn.T.  The destination takes no qualifier in
	// either shape (DDI0487J CMP<cc> (vectors) and (wide elements); the
	// binutils-gdb 2.46.1 aarch64-tbl.h entry spells <pd>.<T> alone).
	if pd.Arr != zn.Arr {
		return nil, fmt.Errorf("%s: operand 4 carries arrangement %s, want %s", in.Name, pd.Arr, zn.Arr)
	}
	if pd.Qual != ExtQualNone {
		return nil, fmt.Errorf("%s: operand 4 takes no qualifier, got %q", in.Name, pd.Qual)
	}
	size, err := in.zSize(zn.Arr)
	if err != nil {
		return nil, err
	}
	word := in.Word
	if in.Swap {
		// The alias crosses the sources into the twin's word: the spelled
		// first operand reaches the first-source field, the spelled second
		// the second-source field, so the reversed condition holds over the
		// same comparison the twin computes.
		word = extSet(word, extFieldRm, uint32(zn.Reg))
		word = extSet(word, extFieldRn, uint32(zm.Reg))
	} else {
		word = extSet(word, extFieldRm, uint32(zm.Reg))
		word = extSet(word, extFieldRn, uint32(zn.Reg))
	}
	word = extSet(word, extFieldPgN, uint32(pg.Reg))
	word = extSet(word, extFieldPd, uint32(pd.Reg))
	if size != 0 {
		word = extSet(word, in.Size, size)
	}
	return extWordLE(word), nil
}

func (in ExtInstr) encodeLongMul(ops []ExtOperand) ([]byte, error) {
	za, zn, zm := ops[0], ops[1], ops[2]
	if err := in.zVector(za, 1); err != nil {
		return nil, err
	}
	if in.Arr != ExtArrNone && za.Arr != in.Arr {
		return nil, fmt.Errorf("%s: operand 1 carries arrangement %s, want %s", in.Name, za.Arr, in.Arr)
	}
	if err := in.zVector(zn, 2); err != nil {
		return nil, err
	}
	if zn.Arr != za.Arr {
		return nil, fmt.Errorf("%s: operands 1 and 2 carry arrangements %s and %s, they must match", in.Name, za.Arr, zn.Arr)
	}
	if zm.Kind != ExtZReg {
		return nil, fmt.Errorf("%s: operand 3 wants a scalable vector register, got %s", in.Name, zm.Kind)
	}
	if zm.Reg < 0 || zm.Reg > 31 {
		return nil, fmt.Errorf("%s: operand 3 is Z%d, outside Z0-Z31", in.Name, zm.Reg)
	}
	if zm.Arr != za.Arr+1 {
		return nil, fmt.Errorf("%s: operand 3 carries arrangement %s, want %s", in.Name, zm.Arr, za.Arr+1)
	}
	word := in.Word
	word = extSet(word, extFieldRm, uint32(za.Reg))
	word = extSet(word, extFieldRn, uint32(zn.Reg))
	word = extSet(word, extFieldRd, uint32(zm.Reg))
	return extWordLE(word), nil
}

// sharedSize returns the one element-size encoding the given arrangements
// agree on, or an error when any operand is bare, they disagree, or the
// arrangement has no size field.
func (in ExtInstr) sharedSize(arrs ...ExtArrangement) (uint32, error) {
	arr := arrs[0]
	for i, a := range arrs {
		if a == ExtArrNone {
			return 0, fmt.Errorf("%s: operand %d carries no arrangement suffix", in.Name, i+1)
		}
		if a != arr {
			return 0, fmt.Errorf("%s: operand %d carries arrangement %s, want %s",
				in.Name, i+1, a, arr)
		}
	}
	size, ok := arr.sizeBits()
	if !ok {
		return 0, fmt.Errorf("%s: arrangement %s has no size encoding in this class", in.Name, arr)
	}
	return size, nil
}

// setDestAndSize fills the destructive destination register and the size
// field from the arrangement the vector carries.
func (in ExtInstr) setDestAndSize(word uint32, zdn ExtOperand) (uint32, error) {
	if zdn.Kind != ExtZReg {
		return 0, fmt.Errorf("%s: operand 2 wants a scalable vector register, got %s",
			in.Name, zdn.Kind)
	}
	if zdn.Reg < 0 || zdn.Reg > 31 {
		return 0, fmt.Errorf("%s: operand 2 is Z%d, outside Z0-Z31", in.Name, zdn.Reg)
	}
	size, ok := zdn.Arr.sizeBits()
	if !ok {
		return 0, fmt.Errorf("%s: arrangement %s has no size encoding in this class", in.Name, zdn.Arr)
	}
	word = extSet(word, extFieldRd, uint32(zdn.Reg))
	word = extSet(word, in.Size, size)
	return word, nil
}

// sharedArrangement returns the one arrangement all vector operands carry, or
// an error when any operand is bare or they disagree.
func (in ExtInstr) sharedArrangement(ops []ExtOperand) (ExtArrangement, error) {
	arr := ops[0].Arr
	for i, op := range ops {
		if op.Arr == ExtArrNone {
			return 0, fmt.Errorf("%s: operand %d carries no arrangement suffix", in.Name, i+1)
		}
		if op.Arr != arr {
			return 0, fmt.Errorf("%s: operand %d carries arrangement %s, want %s",
				in.Name, i+1, op.Arr, arr)
		}
	}
	return arr, nil
}

// extWordLE returns a 32-bit encoding word as 4 little-endian bytes.
func extWordLE(w uint32) []byte {
	return []byte{byte(w), byte(w >> 8), byte(w >> 16), byte(w >> 24)}
}

// --- the arm64 SVE/SVE2 table ------------------------------------------------

// arm64Extensions is the extended instruction layer of arm64: the SVE and
// SVE2 integer add/subtract/multiply family.  The Go toolchain knows none of
// these; the encodings are transcribed from the ARM Architecture Reference
// Manual (DDI 0487J, Part C, Chapter C8, the alphabetical list of SVE
// instructions) and cross-checked against the GNU assembler's and LLVM's
// published encodings.
var arm64Extensions = []ExtInstr{
	// Unpredicated three-vector forms: ADD Z0.S, Z1.S, Z2.S.
	{Name: "ADD", Summary: "Add scalable vector elements, unpredicated",
		Word: 0x04200000, Form: ExtFormVectors, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: ADD (vectors, unpredicated)"},
	{Name: "SUB", Summary: "Subtract scalable vector elements, unpredicated",
		Word: 0x04200400, Form: ExtFormVectors, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: SUB (vectors, unpredicated)"},
	{Name: "SQADD", Summary: "Add signed saturating scalable vector elements, unpredicated",
		Word: 0x04201000, Form: ExtFormVectors, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: SQADD (vectors, unpredicated)"},
	{Name: "UQADD", Summary: "Add unsigned saturating scalable vector elements, unpredicated",
		Word: 0x04201400, Form: ExtFormVectors, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: UQADD (vectors, unpredicated)"},
	{Name: "SQSUB", Summary: "Subtract signed saturating scalable vector elements, unpredicated",
		Word: 0x04201800, Form: ExtFormVectors, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: SQSUB (vectors, unpredicated)"},
	{Name: "UQSUB", Summary: "Subtract unsigned saturating scalable vector elements, unpredicated",
		Word: 0x04201c00, Form: ExtFormVectors, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: UQSUB (vectors, unpredicated)"},
	{Name: "MUL", Summary: "Multiply scalable vector elements, unpredicated",
		Word: 0x04206000, Form: ExtFormVectors, Size: extSizeBHSD, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: MUL (vectors, unpredicated)"},
	{Name: "SMULH", Summary: "Multiply signed scalable vector elements, keeping the high half, unpredicated",
		Word: 0x04206800, Form: ExtFormVectors, Size: extSizeBHSD, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: SMULH (vectors, unpredicated)"},
	{Name: "UMULH", Summary: "Multiply unsigned scalable vector elements, keeping the high half, unpredicated",
		Word: 0x04206c00, Form: ExtFormVectors, Size: extSizeBHSD, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: UMULH (vectors, unpredicated)"},

	// Governed destructive forms, merging: ADD Z1.S, P0/M, Z0.S.
	{Name: "ADD", Summary: "Add scalable vector elements under a governing predicate, merging",
		Word: 0x04000000, Form: ExtFormPredicated, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: ADD (vectors, predicated)"},
	{Name: "SUB", Summary: "Subtract scalable vector elements under a governing predicate, merging",
		Word: 0x04010000, Form: ExtFormPredicated, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: SUB (vectors, predicated)"},
	{Name: "SUBR", Summary: "Reverse-subtract scalable vector elements under a governing predicate, merging",
		Word: 0x04030000, Form: ExtFormPredicated, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: SUBR (vectors, predicated)"},
	{Name: "MUL", Summary: "Multiply scalable vector elements under a governing predicate, merging",
		Word: 0x04100000, Form: ExtFormPredicated, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: MUL (vectors, predicated)"},
	{Name: "SMULH", Summary: "Multiply signed scalable vector elements, keeping the high half, under a governing predicate, merging",
		Word: 0x04120000, Form: ExtFormPredicated, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: SMULH (vectors, predicated)"},
	{Name: "UMULH", Summary: "Multiply unsigned scalable vector elements, keeping the high half, under a governing predicate, merging",
		Word: 0x04130000, Form: ExtFormPredicated, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: UMULH (vectors, predicated)"},

	// Immediate forms: ADD $255, Z0.S.
	{Name: "ADD", Summary: "Add an unsigned immediate to scalable vector elements",
		Word: 0x2520c000, Form: ExtFormImmediate, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: ADD (vectors, immediate)"},
	{Name: "SUB", Summary: "Subtract an unsigned immediate from scalable vector elements",
		Word: 0x2521c000, Form: ExtFormImmediate, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: SUB (vectors, immediate)"},
	{Name: "SUBR", Summary: "Subtract scalable vector elements from an unsigned immediate",
		Word: 0x2523c000, Form: ExtFormImmediate, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: SUBR (vectors, immediate)"},
	{Name: "SQADD", Summary: "Add a signed saturating unsigned immediate to scalable vector elements",
		Word: 0x2524c000, Form: ExtFormImmediate, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: SQADD (vectors, immediate)"},
	{Name: "UQADD", Summary: "Add an unsigned saturating immediate to scalable vector elements",
		Word: 0x2525c000, Form: ExtFormImmediate, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: UQADD (vectors, immediate)"},
	{Name: "SQSUB", Summary: "Subtract an unsigned immediate from scalable vector elements with signed saturation",
		Word: 0x2526c000, Form: ExtFormImmediate, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: SQSUB (vectors, immediate)"},
	{Name: "UQSUB", Summary: "Subtract an unsigned immediate from scalable vector elements with unsigned saturation",
		Word: 0x2527c000, Form: ExtFormImmediate, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: UQSUB (vectors, immediate)"},

	// The signed immediate of the multiply class: MUL $-128, Z0.B.
	{Name: "MUL", Summary: "Multiply scalable vector elements by a signed immediate",
		Word: 0x2530c000, Form: ExtFormSignedImmediate, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: MUL (vectors, immediate)"},

	// --- the SVE and SVE2.1 predicate family ---------------------------------
	//
	// The classes below operate on predicates and predicate-as-counter
	// registers.  Their encodings follow the field layouts the ARM
	// Architecture Reference Manual's SVE2.1 predicate classes give, as laid
	// out in the toolchain's generated encoding table
	// (cmd/internal/obj/arm64/inst_gen.go, itself generated by
	// x/arch/arm64/instgen from Arm's official ISA description) and in its
	// generated corpus file arm64sveenc.s: the golden test pins every
	// corpus line of each class byte for byte, so no class rests on
	// transcription alone.  The toolchain's spellings are kept, including
	// its P prefix on the predicate-register instructions (PRDFFR for
	// RDFFR, PPTRUE for PTRUE, PREV for the predicate REV), because those
	// are the names the corpus assembles under.

	// Predicate logical operations, SVE2.1: PAND P4.B, P2.B, P1.Z, P14.B.
	{Name: "PAND", Summary: "And predicates over a governing predicate's active lanes",
		Word: 0x25004000, Form: ExtFormPredicateLogical, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: AND (predicates) as PAND; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN and"},
	{Name: "PANDS", Summary: "And predicates, setting the condition flags",
		Word: 0x25404000, Form: ExtFormPredicateLogical, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: ANDS (predicates) as PANDS; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN ands"},
	{Name: "PBIC", Summary: "And-complement predicates over a governing predicate's active lanes",
		Word: 0x25004010, Form: ExtFormPredicateLogical, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: BIC (predicates) as PBIC; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN bic"},
	{Name: "PBICS", Summary: "And-complement predicates, setting the condition flags",
		Word: 0x25404010, Form: ExtFormPredicateLogical, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: BICS (predicates) as PBICS; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN bics"},
	{Name: "PEOR", Summary: "Exclusive-or predicates over a governing predicate's active lanes",
		Word: 0x25004200, Form: ExtFormPredicateLogical, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: EOR (predicates) as PEOR; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN eor"},
	{Name: "PEORS", Summary: "Exclusive-or predicates, setting the condition flags",
		Word: 0x25404200, Form: ExtFormPredicateLogical, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: EORS (predicates) as PEORS; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN eors"},
	{Name: "PNAND", Summary: "And-complement two predicates into one",
		Word: 0x25804210, Form: ExtFormPredicateLogical, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: NAND (predicates) as PNAND; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN nand"},
	{Name: "PNANDS", Summary: "And-complement two predicates, setting the condition flags",
		Word: 0x25c04210, Form: ExtFormPredicateLogical, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: NANDS (predicates) as PNANDS; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN nands"},
	{Name: "PNOR", Summary: "Or-complement two predicates into one",
		Word: 0x25804200, Form: ExtFormPredicateLogical, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: NOR (predicates) as PNOR; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN nor"},
	{Name: "PNORS", Summary: "Or-complement two predicates, setting the condition flags",
		Word: 0x25c04200, Form: ExtFormPredicateLogical, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: NORS (predicates) as PNORS; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN nors"},
	{Name: "PORN", Summary: "Or-complement two predicates into one, complement reversed",
		Word: 0x25804010, Form: ExtFormPredicateLogical, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: ORN (predicates) as PORN; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN orn"},
	{Name: "PORNS", Summary: "Or-complement two predicates, complement reversed, setting the flags",
		Word: 0x25c04010, Form: ExtFormPredicateLogical, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: ORNS (predicates) as PORNS; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN orns"},
	{Name: "PORR", Summary: "Or two predicates into one",
		Word: 0x25804000, Form: ExtFormPredicateLogical, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: ORR (predicates) as PORR; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN orr"},
	{Name: "PORRS", Summary: "Or two predicates, setting the condition flags",
		Word: 0x25c04000, Form: ExtFormPredicateLogical, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: ORRS (predicates) as PORRS; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN orrs"},
	{Name: "PSEL", Summary: "Select predicate elements by a governing predicate",
		Word: 0x25004210, Form: ExtFormPredicateSelect, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: SEL (predicates) as PSEL; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN sel"},

	// Break operations, SVE2.1 generalised breaks.
	{Name: "PBRKA", Summary: "Break after the first true of the governing predicate",
		Word: 0x25104000, Form: ExtFormPredicateBreak, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: BRKA (predicates) as PBRKA; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN brka"},
	{Name: "PBRKAS", Summary: "Break after the first false, setting the condition flags",
		Word: 0x25504000, Form: ExtFormPredicateBreakZero, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: BRKAS (predicates) as PBRKAS; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN brkas"},
	{Name: "PBRKB", Summary: "Break before the first true of the governing predicate",
		Word: 0x25904000, Form: ExtFormPredicateBreak, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: BRKB (predicates) as PBRKB; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN brkb"},
	{Name: "PBRKBS", Summary: "Break before the first false, setting the condition flags",
		Word: 0x25d04000, Form: ExtFormPredicateBreakZero, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: BRKBS (predicates) as PBRKBS; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN brkbs"},
	{Name: "PBRKN", Summary: "Break after the first true of the second source",
		Word: 0x25184000, Form: ExtFormPredicateLogicalDest, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: BRKN (predicates) as PBRKN; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN brkn"},
	{Name: "PBRKNS", Summary: "Break after the first true of the second source, setting the flags",
		Word: 0x25584000, Form: ExtFormPredicateLogicalDest, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: BRKNS (predicates) as PBRKNS; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN brkns"},
	{Name: "PBRKPA", Summary: "Break after the first true, preserving the first source's leading lanes",
		Word: 0x2500c000, Form: ExtFormPredicateLogical, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: BRKPA (predicates) as PBRKPA; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN brkpa"},
	{Name: "PBRKPAS", Summary: "Break propagating after the first false, setting the flags",
		Word: 0x2540c000, Form: ExtFormPredicateLogical, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: BRKPAS (predicates) as PBRKPAS; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN brkpas"},
	{Name: "PBRKPB", Summary: "Break propagating before the first true",
		Word: 0x2500c010, Form: ExtFormPredicateLogical, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: BRKPB (predicates) as PBRKPB; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN brkpb"},
	{Name: "PBRKPBS", Summary: "Break propagating before the first false, setting the flags",
		Word: 0x2540c010, Form: ExtFormPredicateLogical, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: BRKPBS (predicates) as PBRKPBS; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN brkpbs"},

	// Predicate permutations, SVE2.1.
	{Name: "PTRN1", Summary: "Transpose odd predicate elements",
		Word: 0x05205000, Form: ExtFormPredicatePermute, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: TRN1 (predicates) as PTRN1; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN trn1"},
	{Name: "PTRN2", Summary: "Transpose even predicate elements",
		Word: 0x05205400, Form: ExtFormPredicatePermute, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: TRN2 (predicates) as PTRN2; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN trn2"},
	{Name: "PUZP1", Summary: "Unzip odd predicate elements",
		Word: 0x05204800, Form: ExtFormPredicatePermute, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: UZP1 (predicates) as PUZP1; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN uzp1"},
	{Name: "PUZP2", Summary: "Unzip even predicate elements",
		Word: 0x05204c00, Form: ExtFormPredicatePermute, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: UZP2 (predicates) as PUZP2; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN uzp2"},
	{Name: "PZIP1", Summary: "Zip odd predicate elements",
		Word: 0x05204000, Form: ExtFormPredicatePermute, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: ZIP1 (predicates) as PZIP1; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN zip1"},
	{Name: "PZIP2", Summary: "Zip even predicate elements",
		Word: 0x05204400, Form: ExtFormPredicatePermute, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: ZIP2 (predicates) as PZIP2; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN zip2"},

	// Predicate initialise, test and permute singles.
	{Name: "PPFALSE", Summary: "Initialise a predicate to false",
		Word: 0x2518e400, Form: ExtFormPredicateOne, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: PFALSE as PPFALSE; inst_gen.go + arm64sveenc.s"},
	{Name: "PPFIRST", Summary: "Set the first active element of a predicate",
		Word: 0x2558c000, Form: ExtFormPredicateFirst, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: PFIRST as PPFIRST; inst_gen.go + arm64sveenc.s"},
	{Name: "PPNEXT", Summary: "Set the next active element of a predicate",
		Word: 0x2519c400, Form: ExtFormPredicateNext, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: PNEXT as PPNEXT; inst_gen.go + arm64sveenc.s"},
	{Name: "PPTEST", Summary: "Test a predicate against a governing predicate, setting the flags",
		Word: 0x2550c000, Form: ExtFormPredicateTest, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: PTEST as PPTEST; inst_gen.go + arm64sveenc.s"},
	{Name: "PPTRUE", Summary: "Initialise a predicate-as-counter register from a pattern",
		Word: 0x25207810, Form: ExtFormPredicateCounter, Size: extSizeBHSD, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: PTRUE (counter form) as PPTRUE; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p1_SME2_INSN ptrue"},
	{Name: "PPUNPKHI", Summary: "Unpack the even elements of a half-word predicate",
		Word: 0x05314000, Form: ExtFormPredicateUnpack, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: PUNPKHI as PPUNPKHI; inst_gen.go + arm64sveenc.s"},
	{Name: "PPUNPKLO", Summary: "Unpack the odd elements of a half-word predicate",
		Word: 0x05304000, Form: ExtFormPredicateUnpack, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: PUNPKLO as PPUNPKLO; inst_gen.go + arm64sveenc.s"},

	// First-fault register and predicate reverse.
	{Name: "PRDFFR", Summary: "Read the first-fault register to a predicate, zeroing",
		Word: 0x2518f000, Form: ExtFormPredicateFFRRead, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: RDFFR (predicated) as PRDFFR; inst_gen.go + arm64sveenc.s"},
	{Name: "PRDFFR", Summary: "Read the first-fault register to a predicate whole",
		Word: 0x2519f000, Form: ExtFormPredicateOne, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: RDFFR (unpredicated) as PRDFFR; inst_gen.go + arm64sveenc.s"},
	{Name: "PRDFFRS", Summary: "Read the first-fault register to a predicate, zeroing, setting the flags",
		Word: 0x2558f000, Form: ExtFormPredicateFFRRead, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: RDFFRS as PRDFFRS; inst_gen.go + arm64sveenc.s"},
	{Name: "PWRFFR", Summary: "Write the first-fault register from a predicate",
		Word: 0x25289000, Form: ExtFormPredicateWrite, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: WRFFR as PWRFFR; inst_gen.go + arm64sveenc.s"},
	{Name: "PREV", Summary: "Reverse the elements of a predicate",
		Word: 0x05344000, Form: ExtFormPredicateMove, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: REV (predicate) as PREV; inst_gen.go + arm64sveenc.s"},
	{Name: "SETFFR", Summary: "Set the first-fault register to all true",
		Word: 0x252c9000, Form: ExtFormNone, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: SETFFR; inst_gen.go + arm64sveenc.s"},

	// While compares: build a predicate from a scalar loop condition.
	{Name: "PWHILEGE", Summary: "Build a predicate while the signed greater-or-equal comparison holds",
		Word: 0x25201000, Form: ExtFormWhile, Size: extSizeBHSD, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: WHILEGE (vectors) as PWHILEGE; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2_INSN whilege"},
	{Name: "PWHILEGT", Summary: "Build a predicate while the signed greater comparison holds",
		Word: 0x25201010, Form: ExtFormWhile, Size: extSizeBHSD, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: WHILEGT (vectors) as PWHILEGT; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2_INSN whilegt"},
	{Name: "PWHILEHI", Summary: "Build a predicate while the unsigned higher comparison holds",
		Word: 0x25201810, Form: ExtFormWhile, Size: extSizeBHSD, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: WHILEHI (vectors) as PWHILEHI; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2_INSN whilehi"},
	{Name: "PWHILEHS", Summary: "Build a predicate while the unsigned higher-or-same comparison holds",
		Word: 0x25201800, Form: ExtFormWhile, Size: extSizeBHSD, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: WHILEHS (vectors) as PWHILEHS; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2_INSN whilehs"},
	{Name: "PWHILELE", Summary: "Build a predicate while the signed less-or-equal comparison holds",
		Word: 0x25201410, Form: ExtFormWhile, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: WHILELE as PWHILELE; inst_gen.go + arm64sveenc.s"},
	{Name: "PWHILELO", Summary: "Build a predicate while the unsigned lower comparison holds",
		Word: 0x25201c00, Form: ExtFormWhile, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: WHILELO as PWHILELO; inst_gen.go + arm64sveenc.s"},
	{Name: "PWHILELS", Summary: "Build a predicate while the unsigned lower-or-same comparison holds",
		Word: 0x25201c10, Form: ExtFormWhile, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: WHILELS as PWHILELS; inst_gen.go + arm64sveenc.s"},
	{Name: "PWHILELT", Summary: "Build a predicate while the signed less comparison holds",
		Word: 0x25201400, Form: ExtFormWhile, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: WHILELT as PWHILELT; inst_gen.go + arm64sveenc.s"},
	{Name: "PWHILERW", Summary: "Build a predicate over a read-write region",
		Word: 0x25203010, Form: ExtFormWhile, Size: extSizeBHSD, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J: PWHILERW (SVE2); inst_gen.go + arm64sveenc.s"},
	{Name: "PWHILEWR", Summary: "Build a predicate over a write region",
		Word: 0x25203000, Form: ExtFormWhile, Size: extSizeBHSD, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J: PWHILEWR (SVE2); inst_gen.go + arm64sveenc.s"},

	// --- the SVE2.1 Z-alias permutations, copies and unary forms -------------
	//
	// The Z-prefixed names are the toolchain corpus spellings of the SVE2.1
	// alias families: the unary and binary predicated forms, the immediate
	// aliases, the vector permutations and selects, and the register-copy
	// forms.  Provenance as above: the toolchain encoding table and its
	// generated corpus agree with the manual layouts, and the golden test
	// pins every corpus line of each covered class.
	{Name: "ZABS", Summary: "Z-alias of the predicated form, over a governing predicate",
		Word: 0x0416a000, Form: ExtFormZUnary, Size: extSizeBHSD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE, Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: ABS (predicated, merging) as ZABS; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSNC abs"}, {Name: "ZREVB", Summary: "Reverse byte order within elements, predicated",
		Word: 0x05248000, Form: ExtFormZUnary, Size: extSizeBHSD, Arrs: extArrsHD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: REVB (predicated, merging) as ZREVB; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSNC revb"},
	{Name: "ZREVB", Summary: "Reverse byte order within elements, zeroing",
		Word: 0x0524a000, Form: ExtFormZUnary, Size: extSizeBHSD, Arrs: extArrsHD, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: REVB (predicated, zeroing) as ZREVB; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p2_SME2p2_INSN revb"},
	{Name: "ZREVH", Summary: "Reverse halfword order within elements, predicated",
		Word: 0x05a58000, Form: ExtFormZUnary, Size: extSizeBHSD, Arrs: extArrsSD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: REVH (predicated, merging) as ZREVH; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSNC revh"},
	{Name: "ZREVH", Summary: "Reverse halfword order within elements, zeroing",
		Word: 0x05a5a000, Form: ExtFormZUnary, Size: extSizeBHSD, Arrs: extArrsSD, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: REVH (predicated, zeroing) as ZREVH; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p2_SME2p2_INSN revh"},
	{Name: "ZSXTB", Summary: "Sign-extend bytes to the element width, predicated",
		Word: 0x0410a000, Form: ExtFormZUnary, Size: extSizeBHSD, Arrs: extArrsHD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: SXTB (predicated, merging) as ZSXTB; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSNC sxtb"},
	{Name: "ZSXTB", Summary: "Sign-extend bytes to the element width, zeroing",
		Word: 0x0400a000, Form: ExtFormZUnary, Size: extSizeBHSD, Arrs: extArrsHD, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: SXTB (predicated, zeroing) as ZSXTB; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p2_SME2p2_INSN sxtb"},
	{Name: "ZSXTH", Summary: "Sign-extend halfwords to the element width, predicated",
		Word: 0x0492a000, Form: ExtFormZUnary, Size: extSizeBHSD, Arrs: extArrsSD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: SXTH (predicated, merging) as ZSXTH; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSNC sxth"},
	{Name: "ZSXTH", Summary: "Sign-extend halfwords to the element width, zeroing",
		Word: 0x0482a000, Form: ExtFormZUnary, Size: extSizeBHSD, Arrs: extArrsSD, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: SXTH (predicated, zeroing) as ZSXTH; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p2_SME2p2_INSN sxth"},
	{Name: "ZUXTB", Summary: "Zero-extend bytes to the element width, predicated",
		Word: 0x0411a000, Form: ExtFormZUnary, Size: extSizeBHSD, Arrs: extArrsHD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: UXTB (predicated, merging) as ZUXTB; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSNC uxtb"},
	{Name: "ZUXTB", Summary: "Zero-extend bytes to the element width, zeroing",
		Word: 0x0401a000, Form: ExtFormZUnary, Size: extSizeBHSD, Arrs: extArrsHD, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: UXTB (predicated, zeroing) as ZUXTB; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p2_SME2p2_INSN uxtb"},
	{Name: "ZUXTH", Summary: "Zero-extend halfwords to the element width, predicated",
		Word: 0x0493a000, Form: ExtFormZUnary, Size: extSizeBHSD, Arrs: extArrsSD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: UXTH (predicated, merging) as ZUXTH; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSNC uxth"},
	{Name: "ZUXTH", Summary: "Zero-extend halfwords to the element width, zeroing",
		Word: 0x0483a000, Form: ExtFormZUnary, Size: extSizeBHSD, Arrs: extArrsSD, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: UXTH (predicated, zeroing) as ZUXTH; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p2_SME2p2_INSN uxth"},

	{Name: "ZABS", Summary: "Z-alias of the predicated form, over a governing predicate",
		Word: 0x0406a000, Form: ExtFormZUnary, Size: extSizeBHSD, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2, Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: ABS (predicated, zeroing) as ZABS; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p2_SME2p2_INSN abs"},
	{Name: "ZADD", Summary: "Z-alias of the predicated binary form, source copy spelled",
		Word: 0x04000000, Form: ExtFormZPredicatedSource, Size: extSizeBHSD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE, Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: ADD (predicated, merging) as ZADD; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSNC add"},
	{Name: "ZADD", Summary: "Z-alias of the unpredicated three-vector form",
		Word: 0x04200000, Form: ExtFormVectorsZm, Size: extSizeBHSD, Feature: ExtFeatureSVE, Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: ADD (vectors, unpredicated) as ZADD; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN add"},
	{Name: "ZADD", Summary: "Z-alias of the immediate form, destination copy spelled",
		Word: 0x2520c000, Form: ExtFormZImmediateSource, Size: extSizeBHSD, Feature: ExtFeatureSVE, Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: ADD (immediates) as ZADD; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSNC add"},
	{Name: "ZAND", Summary: "Z-alias of the unpredicated three-vector form, locked to .D",
		Word: 0x04203000, Form: ExtFormVectorsZm, Arr: ExtArrD, Feature: ExtFeatureSVE, Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: AND (vectors, unpredicated) as ZAND; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN and"},
	{Name: "ZAND", Summary: "Z-alias of the predicated binary form, source copy spelled",
		Word: 0x041a0000, Form: ExtFormZPredicatedSource, Size: extSizeBHSD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE, Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: AND (predicated, merging) as ZAND; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSNC and"},
	{Name: "ZBIC", Summary: "Z-alias of the unpredicated three-vector form, locked to .D",
		Word: 0x04e03000, Form: ExtFormVectorsZm, Arr: ExtArrD, Feature: ExtFeatureSVE, Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: BIC (vectors, unpredicated) as ZBIC; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN bic"},
	{Name: "ZBIC", Summary: "Z-alias of the predicated binary form, source copy spelled",
		Word: 0x041b0000, Form: ExtFormZPredicatedSource, Size: extSizeBHSD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE, Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: BIC (predicated, merging) as ZBIC; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSNC bic"},
	{Name: "ZCLS", Summary: "Z-alias of the predicated form, over a governing predicate",
		Word: 0x0418a000, Form: ExtFormZUnary, Size: extSizeBHSD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE, Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: CLS (predicated, merging) as ZCLS; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSNC cls"},
	{Name: "ZCLS", Summary: "Z-alias of the predicated form, over a governing predicate",
		Word: 0x0408a000, Form: ExtFormZUnary, Size: extSizeBHSD, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2, Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: CLS (predicated, zeroing) as ZCLS; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p2_SME2p2_INSN cls"},
	{Name: "ZCLZ", Summary: "Z-alias of the predicated form, over a governing predicate",
		Word: 0x0419a000, Form: ExtFormZUnary, Size: extSizeBHSD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE, Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: CLZ (predicated, merging) as ZCLZ; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSNC clz"},
	{Name: "ZCLZ", Summary: "Z-alias of the predicated form, over a governing predicate",
		Word: 0x0409a000, Form: ExtFormZUnary, Size: extSizeBHSD, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2, Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: CLZ (predicated, zeroing) as ZCLZ; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p2_SME2p2_INSN clz"},
	{Name: "ZCNOT", Summary: "Z-alias of the predicated form, over a governing predicate",
		Word: 0x041ba000, Form: ExtFormZUnary, Size: extSizeBHSD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE, Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: CNOT (predicated, merging) as ZCNOT; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSNC cnot"},
	{Name: "ZCNOT", Summary: "Z-alias of the predicated form, over a governing predicate",
		Word: 0x040ba000, Form: ExtFormZUnary, Size: extSizeBHSD, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2, Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: CNOT (predicated, zeroing) as ZCNOT; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p2_SME2p2_INSN cnot"},
	{Name: "ZCNT", Summary: "Z-alias of the predicated form, over a governing predicate",
		Word: 0x041aa000, Form: ExtFormZUnary, Size: extSizeBHSD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE, Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: CNT (predicated, merging) as ZCNT; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSNC cnt"},
	{Name: "ZCNT", Summary: "Z-alias of the predicated form, over a governing predicate",
		Word: 0x040aa000, Form: ExtFormZUnary, Size: extSizeBHSD, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2, Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: CNT (predicated, zeroing) as ZCNT; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p2_SME2p2_INSN cnt"},
	// The stored word is the byte form, which binutils-gdb 2.46.1 gates
	// with SVE2p2_SME2p2_INSN; the .S and .D spellings of the same class
	// ride _SVE_INSN, the base-SVE row.  The tag names the gate of the
	// stored word, the Ref names both rows, the one row of the layer whose
	// arrangements split across two gates.
	{Name: "ZCOMPACT", Summary: "Compact or expand over a governing predicate",
		Word: 0x05218000, Form: ExtFormZGov, Size: extSizeBHSD, Feature: ExtFeatureSVE2p2, Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: COMPACT (predicated) as ZCOMPACT; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p2_SME2p2_INSN compact for bytes and halfwords, _SVE_INSN compact for words and doublewords"},
	{Name: "ZDECP", Summary: "Decrement a vector by a predicate's active elements",
		Word: 0x252d8000, Form: ExtFormCountPnVec, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: DECP (vector) as ZDECP; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSNC decp"},
	{Name: "ZDUP", Summary: "Copy or insert a general register, .D locked",
		Word: 0x05e03800, Form: ExtFormZFromGeneral, Arr: ExtArrD, Feature: ExtFeatureSVE, Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: DUP (scalar) as ZDUP; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN dup, Rn_SP"},
	{Name: "ZEOR", Summary: "Z-alias of the unpredicated three-vector form, locked to .D",
		Word: 0x04a03000, Form: ExtFormVectorsZm, Arr: ExtArrD, Feature: ExtFeatureSVE, Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: EOR (vectors, unpredicated) as ZEOR; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN eor"},
	{Name: "ZEOR", Summary: "Z-alias of the predicated binary form, source copy spelled",
		Word: 0x04190000, Form: ExtFormZPredicatedSource, Size: extSizeBHSD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE, Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: EOR (predicated, merging) as ZEOR; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSNC eor"},
	{Name: "ZEXPAND", Summary: "Compact or expand over a governing predicate",
		Word: 0x05318000, Form: ExtFormZGov, Size: extSizeBHSD, Feature: ExtFeatureSVE2p2, Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: EXPAND (predicated) as ZEXPAND; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p2_SME2p2_INSN expand"},
	{Name: "ZINCP", Summary: "Increment a vector by a predicate's active elements",
		Word: 0x252c8000, Form: ExtFormCountPnVec, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: INCP (vector) as ZINCP; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSNC incp"},
	{Name: "ZINSR", Summary: "Copy or insert a general register, .D locked",
		Word: 0x05e43800, Form: ExtFormZFromGeneral, Arr: ExtArrD, Feature: ExtFeatureSVE, Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: INSR as ZINSR; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSNC insr"},
	{Name: "ZLASTA", Summary: "Last active element into a register, .D locked",
		Word: 0x05e0a000, Form: ExtFormZLastReg, Arr: ExtArrD, Feature: ExtFeatureSVE, Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: LASTA (predicated) as ZLASTA; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN lasta"},
	{Name: "ZLASTB", Summary: "Last active element into a register, .D locked",
		Word: 0x05e1a000, Form: ExtFormZLastReg, Arr: ExtArrD, Feature: ExtFeatureSVE, Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: LASTB (predicated) as ZLASTB; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN lastb"},
	// Oracle hold-out: MOVPRFX is the one family where the two sources
	// contradict each other and the registry follows neither blindly.  The
	// binutils side lays both spellings under _SVE_INSNC, the FEAT_SVE
	// macro:
	//   _SVE_INSNC ("movprfx", 0x04102000, 0xff3ee000, sve_movprfx, 0, OP3 (SVE_Zd, SVE_Pg3, SVE_Zn), OP_SVE_VPV_BHSD, F_SCAN, C_SCAN_MOVPRFX, 0)
	// and, unpredicated:
	//   _SVE_INSNC ("movprfx", 0x0420bc00, 0xfffffc00, sve_misc, 0, OP2 (SVE_Zd, SVE_Zn), {}, F_SCAN, C_SCAN_MOVPRFX, 0)
	// but those rows are F_SCAN scan helpers, not real encodings.  The Arm
	// side, DDI 0487, gates MOVPRFX with FEAT_SVE2, the claim the Go corpus
	// confirms by carrying the prefix in its SVE2 space.  The tag stays
	// sve2p1, the reading the layer was audited against, and no retag
	// follows the macro here.
	{Name: "ZMOVPRFX", Summary: "Z-alias of the predicated form, merging predicate",
		Word: 0x04112000, Form: ExtFormZUnary, Size: extSizeBHSD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE2p1, Ref: "ARM DDI 0487J SVE2.1: ZMOVPRFX; inst_gen.go + arm64sveenc.s"},
	{Name: "ZMOVPRFX", Summary: "Z-alias of the predicated form, zeroing predicate",
		Word: 0x04102000, Form: ExtFormZUnary, Size: extSizeBHSD, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p1, Ref: "ARM DDI 0487J SVE2.1: ZMOVPRFX; inst_gen.go + arm64sveenc.s"},
	{Name: "ZREVD", Summary: "Reverse the order of quadwords, zeroing",
		Word: 0x052ea000, Form: ExtFormZUnary, PgQual: ExtQualZeroing, Arr: ExtArrQ, Feature: ExtFeatureSVE2p2, Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: REVD (predicated, zeroing) as ZREVD; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p2_SME2p2_INSN revd"},
	{Name: "ZREVW", Summary: "Reverse word order within doublewords, zeroing",
		Word: 0x05e6a000, Form: ExtFormZUnary, PgQual: ExtQualZeroing, Arr: ExtArrD, Feature: ExtFeatureSVE2p2, Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: REVW (predicated, zeroing) as ZREVW; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p2_SME2p2_INSN revw"},
	{Name: "ZSXTW", Summary: "Sign-extend words to doublewords, zeroing",
		Word: 0x04c4a000, Form: ExtFormZUnary, PgQual: ExtQualZeroing, Arr: ExtArrD, Feature: ExtFeatureSVE2p2, Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: SXTW (predicated, zeroing) as ZSXTW; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p2_SME2p2_INSN sxtw"},
	{Name: "ZUXTW", Summary: "Zero-extend words to doublewords, zeroing",
		Word: 0x04c5a000, Form: ExtFormZUnary, PgQual: ExtQualZeroing, Arr: ExtArrD, Feature: ExtFeatureSVE2p2, Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: UXTW (predicated, zeroing) as ZUXTW; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p2_SME2p2_INSN uxtw"},
	// Oracle hold-out: the same MOVPRFX conflict as the predicated
	// spellings above, quoted there; the tag stays sve2p1.
	{Name: "ZMOVPRFX", Summary: "MOVPRFX prefix spelling without arrangements",
		Word: 0x0420bc00, Form: ExtFormZMoveBare, Feature: ExtFeatureSVE2p1, Ref: "ARM DDI 0487J SVE2.1: ZMOVPRFX; inst_gen.go + arm64sveenc.s"},
	{Name: "ZMUL", Summary: "Z-alias of the predicated binary form, source copy spelled",
		Word: 0x04100000, Form: ExtFormZPredicatedSource, Size: extSizeBHSD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: MUL (predicated, merging) as ZMUL; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSNC mul"},
	{Name: "ZMUL", Summary: "Z-alias of the unpredicated three-vector form",
		Word: 0x04206000, Form: ExtFormVectorsZm, Size: extSizeBHSD, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: MUL (vectors, unpredicated) as ZMUL; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2_INSN mul"},
	{Name: "ZNEG", Summary: "Z-alias of the predicated form, over a governing predicate",
		Word: 0x0417a000, Form: ExtFormZUnary, Size: extSizeBHSD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE, Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: NEG (predicated, merging) as ZNEG; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSNC neg"},
	{Name: "ZNEG", Summary: "Z-alias of the predicated form, over a governing predicate",
		Word: 0x0407a000, Form: ExtFormZUnary, Size: extSizeBHSD, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2, Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: NEG (predicated, zeroing) as ZNEG; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p2_SME2p2_INSN neg"},
	{Name: "ZNOT", Summary: "Z-alias of the predicated form, over a governing predicate",
		Word: 0x041ea000, Form: ExtFormZUnary, Size: extSizeBHSD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE, Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: NOT (predicated, merging) as ZNOT; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSNC not"},
	{Name: "ZNOT", Summary: "Z-alias of the predicated form, over a governing predicate",
		Word: 0x040ea000, Form: ExtFormZUnary, Size: extSizeBHSD, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2, Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: NOT (predicated, zeroing) as ZNOT; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p2_SME2p2_INSN not"},
	{Name: "ZORR", Summary: "Z-alias of the unpredicated three-vector form, locked to .D",
		Word: 0x04603000, Form: ExtFormVectorsZm, Arr: ExtArrD, Feature: ExtFeatureSVE, Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: ORR (vectors, unpredicated) as ZORR; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN orr"},
	{Name: "ZORR", Summary: "Z-alias of the predicated binary form, source copy spelled",
		Word: 0x04180000, Form: ExtFormZPredicatedSource, Size: extSizeBHSD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE, Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: ORR (predicated, merging) as ZORR; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSNC orr"},
	{Name: "ZRBIT", Summary: "Z-alias of the predicated form, over a governing predicate",
		Word: 0x05278000, Form: ExtFormZUnary, Size: extSizeBHSD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE, Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: RBIT (predicated, merging) as ZRBIT; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSNC rbit"},
	{Name: "ZRBIT", Summary: "Z-alias of the predicated form, over a governing predicate",
		Word: 0x0527a000, Form: ExtFormZUnary, Size: extSizeBHSD, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2, Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: RBIT (predicated, zeroing) as ZRBIT; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p2_SME2p2_INSN rbit"},
	{Name: "ZREV", Summary: "Reverse the elements of a vector",
		Word: 0x05383800, Form: ExtFormZMove, Size: extSizeBHSD, Feature: ExtFeatureSVE, Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: REV (vectors) as ZREV; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN rev"},
	{Name: "ZREVD", Summary: "Z-alias of the predicated form, over a governing predicate",
		Word: 0x052e8000, Form: ExtFormZUnary, PgQual: ExtQualMerging, Arr: ExtArrQ, Feature: ExtFeatureSVE2p1, Ref: "ARM DDI 0487J SVE2.1: ZREVD; inst_gen.go + arm64sveenc.s"},
	{Name: "ZREVW", Summary: "Z-alias of the predicated form, over a governing predicate",
		Word: 0x05e68000, Form: ExtFormZUnary, PgQual: ExtQualMerging, Arr: ExtArrD, Feature: ExtFeatureSVE, Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: REVW (predicated, merging) as ZREVW; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSNC revw"},
	{Name: "ZSABD", Summary: "Z-alias of the predicated binary form, source copy spelled",
		Word: 0x040c0000, Form: ExtFormZPredicatedSource, Size: extSizeBHSD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: SABD (predicated, merging) as ZSABD; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSNC sabd"},
	{Name: "ZSEL", Summary: "Select vector elements by a predicate",
		Word: 0x0520c000, Form: ExtFormZSelect, Size: extSizeBHSD, Feature: ExtFeatureSVE, Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: SEL (predicated) as ZSEL; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN sel"},
	{Name: "ZSQABS", Summary: "Z-alias of the predicated form, over a governing predicate",
		Word: 0x4408a000, Form: ExtFormZUnary, Size: extSizeBHSD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE2, Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: SQABS (predicated, merging) as ZSQABS; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2_INSNC sqabs"},
	{Name: "ZSQABS", Summary: "Z-alias of the predicated form, over a governing predicate",
		Word: 0x440aa000, Form: ExtFormZUnary, Size: extSizeBHSD, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2, Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: SQABS (predicated, zeroing) as ZSQABS; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p2_SME2p2_INSN sqabs"},
	{Name: "ZSQDECP", Summary: "Decrement a vector by a predicate's active elements, saturating signed",
		Word: 0x252a8000, Form: ExtFormCountPnVec, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: SQDECP (predicated) as ZSQDECP; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSNC sqdecp"},
	{Name: "ZSQINCP", Summary: "Increment a vector by a predicate's active elements, saturating signed",
		Word: 0x25288000, Form: ExtFormCountPnVec, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: SQINCP (predicated) as ZSQINCP; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSNC sqincp"},
	{Name: "ZSQNEG", Summary: "Z-alias of the predicated form, over a governing predicate",
		Word: 0x4409a000, Form: ExtFormZUnary, Size: extSizeBHSD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE2, Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: SQNEG (predicated, merging) as ZSQNEG; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2_INSNC sqneg"},
	{Name: "ZSQNEG", Summary: "Z-alias of the predicated form, over a governing predicate",
		Word: 0x440ba000, Form: ExtFormZUnary, Size: extSizeBHSD, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2, Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: SQNEG (predicated, zeroing) as ZSQNEG; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p2_SME2p2_INSN sqneg"},
	{Name: "ZSUB", Summary: "Z-alias of the predicated binary form, source copy spelled",
		Word: 0x04010000, Form: ExtFormZPredicatedSource, Size: extSizeBHSD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE, Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: SUB (predicated, merging) as ZSUB; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSNC sub"},
	{Name: "ZSUB", Summary: "Z-alias of the unpredicated three-vector form",
		Word: 0x04200400, Form: ExtFormVectorsZm, Size: extSizeBHSD, Feature: ExtFeatureSVE, Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: SUB (vectors, unpredicated) as ZSUB; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN sub"},
	{Name: "ZSUB", Summary: "Z-alias of the immediate form, destination copy spelled",
		Word: 0x2521c000, Form: ExtFormZImmediateSource, Size: extSizeBHSD, Feature: ExtFeatureSVE, Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: SUB (immediates) as ZSUB; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSNC sub"},
	{Name: "ZSUBR", Summary: "Z-alias of the predicated binary form, source copy spelled",
		Word: 0x04030000, Form: ExtFormZPredicatedSource, Size: extSizeBHSD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE, Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: SUBR (predicated, merging) as ZSUBR; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSNC subr"},
	{Name: "ZSUBR", Summary: "Z-alias of the immediate form, destination copy spelled",
		Word: 0x2523c000, Form: ExtFormZImmediateSource, Size: extSizeBHSD, Feature: ExtFeatureSVE, Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: SUBR (immediates) as ZSUBR; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSNC subr"},
	{Name: "ZSUNPKHI", Summary: "Unpack a byte vector into a wider one",
		Word: 0x05313800, Form: ExtFormZUnpack, Size: extSizeBHSD, Feature: ExtFeatureSVE, Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: SUNPKHI (vectors, unpredicated) as ZSUNPKHI; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN sunpkhi"},
	{Name: "ZSUNPKLO", Summary: "Unpack a byte vector into a wider one",
		Word: 0x05303800, Form: ExtFormZUnpack, Size: extSizeBHSD, Feature: ExtFeatureSVE, Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: SUNPKLO (vectors, unpredicated) as ZSUNPKLO; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN sunpklo"},
	{Name: "ZSXTW", Summary: "Z-alias of the predicated form, over a governing predicate",
		Word: 0x04d4a000, Form: ExtFormZUnary, PgQual: ExtQualMerging, Arr: ExtArrD, Feature: ExtFeatureSVE, Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: SXTW (predicated, merging) as ZSXTW; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSNC sxtw"},
	{Name: "ZTBX", Summary: "Z-alias of the unpredicated three-vector form",
		Word: 0x05202c00, Form: ExtFormVectorsZm, Size: extSizeBHSD, Feature: ExtFeatureSVE2, Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: TBX (vectors, unpredicated) as ZTBX; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2_INSN tbx"},
	{Name: "ZTBXQ", Summary: "Z-alias of the unpredicated three-vector form",
		Word: 0x05203400, Form: ExtFormVectorsZm, Size: extSizeBHSD, Feature: ExtFeatureSVE2p1, Ref: "ARM DDI 0487J SVE2.1: ZTBXQ; inst_gen.go + arm64sveenc.s"},
	{Name: "ZTRN1", Summary: "Z-alias of the unpredicated three-vector form, locked to .Q",
		Word: 0x05a01800, Form: ExtFormVectorsZm, Arr: ExtArrQ, Feature: ExtFeatureF64MM, Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: TRN1 (vectors, unpredicated), FEAT_F64MM as ZTRN1; binutils-gdb 2.46.1 aarch64-tbl.h: F64MATMUL_SVE_INSN trn1"},
	{Name: "ZTRN1", Summary: "Z-alias of the unpredicated three-vector form",
		Word: 0x05207000, Form: ExtFormVectorsZm, Size: extSizeBHSD, Feature: ExtFeatureSVE, Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: TRN1 (vectors, unpredicated) as ZTRN1; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN trn1"},
	{Name: "ZTRN2", Summary: "Z-alias of the unpredicated three-vector form, locked to .Q",
		Word: 0x05a01c00, Form: ExtFormVectorsZm, Arr: ExtArrQ, Feature: ExtFeatureF64MM, Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: TRN2 (vectors, unpredicated), FEAT_F64MM as ZTRN2; binutils-gdb 2.46.1 aarch64-tbl.h: F64MATMUL_SVE_INSN trn2"},
	{Name: "ZTRN2", Summary: "Z-alias of the unpredicated three-vector form",
		Word: 0x05207400, Form: ExtFormVectorsZm, Size: extSizeBHSD, Feature: ExtFeatureSVE, Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: TRN2 (vectors, unpredicated) as ZTRN2; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN trn2"},
	{Name: "ZUUNPKHI", Summary: "Unpack a byte vector into a wider one",
		Word: 0x05333800, Form: ExtFormZUnpack, Size: extSizeBHSD, Feature: ExtFeatureSVE, Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: UUNPKHI (vectors, unpredicated) as ZUUNPKHI; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN uunpkhi"},
	{Name: "ZUUNPKLO", Summary: "Unpack a byte vector into a wider one",
		Word: 0x05323800, Form: ExtFormZUnpack, Size: extSizeBHSD, Feature: ExtFeatureSVE, Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: UUNPKLO (vectors, unpredicated) as ZUUNPKLO; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN uunpklo"},
	{Name: "ZUQDECP", Summary: "Decrement a vector by a predicate's active elements, saturating unsigned",
		Word: 0x252b8000, Form: ExtFormCountPnVec, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: UQDECP (predicated) as ZUQDECP; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSNC uqdecp"},
	{Name: "ZUQINCP", Summary: "Increment a vector by a predicate's active elements, saturating unsigned",
		Word: 0x25298000, Form: ExtFormCountPnVec, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: UQINCP (predicated) as ZUQINCP; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSNC uqincp"},
	{Name: "ZUXTW", Summary: "Z-alias of the predicated form, over a governing predicate",
		Word: 0x04d5a000, Form: ExtFormZUnary, PgQual: ExtQualMerging, Arr: ExtArrD, Feature: ExtFeatureSVE, Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: UXTW (predicated, merging) as ZUXTW; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSNC uxtw"},
	{Name: "ZUZP1", Summary: "Z-alias of the unpredicated three-vector form, locked to .Q",
		Word: 0x05a00800, Form: ExtFormVectorsZm, Arr: ExtArrQ, Feature: ExtFeatureF64MM, Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: UZP1 (vectors, unpredicated), FEAT_F64MM as ZUZP1; binutils-gdb 2.46.1 aarch64-tbl.h: F64MATMUL_SVE_INSN uzp1"},
	{Name: "ZUZP1", Summary: "Z-alias of the unpredicated three-vector form",
		Word: 0x05206800, Form: ExtFormVectorsZm, Size: extSizeBHSD, Feature: ExtFeatureSVE, Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: UZP1 (vectors, unpredicated) as ZUZP1; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN uzp1"},
	{Name: "ZUZP2", Summary: "Z-alias of the unpredicated three-vector form, locked to .Q",
		Word: 0x05a00c00, Form: ExtFormVectorsZm, Arr: ExtArrQ, Feature: ExtFeatureF64MM, Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: UZP2 (vectors, unpredicated), FEAT_F64MM as ZUZP2; binutils-gdb 2.46.1 aarch64-tbl.h: F64MATMUL_SVE_INSN uzp2"},
	{Name: "ZUZP2", Summary: "Z-alias of the unpredicated three-vector form",
		Word: 0x05206c00, Form: ExtFormVectorsZm, Size: extSizeBHSD, Feature: ExtFeatureSVE, Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: UZP2 (vectors, unpredicated) as ZUZP2; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN uzp2"},
	{Name: "ZUZPQ1", Summary: "Z-alias of the unpredicated three-vector form",
		Word: 0x4400e800, Form: ExtFormVectorsZm, Size: extSizeBHSD, Feature: ExtFeatureSVE2p1, Ref: "ARM DDI 0487J SVE2.1: ZUZPQ1; inst_gen.go + arm64sveenc.s"},
	{Name: "ZUZPQ2", Summary: "Z-alias of the unpredicated three-vector form",
		Word: 0x4400ec00, Form: ExtFormVectorsZm, Size: extSizeBHSD, Feature: ExtFeatureSVE2p1, Ref: "ARM DDI 0487J SVE2.1: ZUZPQ2; inst_gen.go + arm64sveenc.s"},
	{Name: "ZZIP1", Summary: "Z-alias of the unpredicated three-vector form, locked to .Q",
		Word: 0x05a00000, Form: ExtFormVectorsZm, Arr: ExtArrQ, Feature: ExtFeatureF64MM, Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: ZIP1 (vectors, unpredicated), FEAT_F64MM as ZZIP1; binutils-gdb 2.46.1 aarch64-tbl.h: F64MATMUL_SVE_INSN zip1"},
	{Name: "ZZIP1", Summary: "Z-alias of the unpredicated three-vector form",
		Word: 0x05206000, Form: ExtFormVectorsZm, Size: extSizeBHSD, Feature: ExtFeatureSVE, Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: ZIP1 (vectors, unpredicated) as ZZIP1; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN zip1"},
	{Name: "ZZIP2", Summary: "Z-alias of the unpredicated three-vector form, locked to .Q",
		Word: 0x05a00400, Form: ExtFormVectorsZm, Arr: ExtArrQ, Feature: ExtFeatureF64MM, Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: ZIP2 (vectors, unpredicated), FEAT_F64MM as ZZIP2; binutils-gdb 2.46.1 aarch64-tbl.h: F64MATMUL_SVE_INSN zip2"},
	{Name: "ZZIP2", Summary: "Z-alias of the unpredicated three-vector form",
		Word: 0x05206400, Form: ExtFormVectorsZm, Size: extSizeBHSD, Feature: ExtFeatureSVE, Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: ZIP2 (vectors, unpredicated) as ZZIP2; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN zip2"},
	{Name: "ZZIPQ1", Summary: "Z-alias of the unpredicated three-vector form",
		Word: 0x4400e000, Form: ExtFormVectorsZm, Size: extSizeBHSD, Feature: ExtFeatureSVE2p1, Ref: "ARM DDI 0487J SVE2.1: ZZIPQ1; inst_gen.go + arm64sveenc.s"},
	{Name: "ZZIPQ2", Summary: "Z-alias of the unpredicated three-vector form",
		Word: 0x4400e400, Form: ExtFormVectorsZm, Size: extSizeBHSD, Feature: ExtFeatureSVE2p1, Ref: "ARM DDI 0487J SVE2.1: ZZIPQ2; inst_gen.go + arm64sveenc.s"},

	// --- the SVE2.1 narrowing two-to-one family ------------------------------
	//
	// The add, rounding add, subtract and rounding subtract narrow steps:
	// two wide vectors combine and the destination keeps the high half of
	// each result, bottom or top.  The sources carry .H, .S or .D and the
	// destination the arrangement one step below; one size field serves
	// both.  Provenance as above: the toolchain encoding table and its
	// generated corpus, both produced from Arm's official ISA description,
	// and the golden test pins every corpus line of the family.
	{Name: "ZADDHNB", Summary: "Add narrow high, bottom half destination",
		Word: 0x45206000, Form: ExtFormNarrow, Size: extSizeBHSD, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: ADDHNB (narrowing vectors, bottom) as ZADDHNB; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2_INSN addhnb"},
	{Name: "ZADDHNT", Summary: "Add narrow high, top half destination",
		Word: 0x45206400, Form: ExtFormNarrow, Size: extSizeBHSD, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: ADDHNT (narrowing vectors, top) as ZADDHNT; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2_INSN addhnt"},
	{Name: "ZRADDHNB", Summary: "Add narrow high with rounding, bottom half destination",
		Word: 0x45206800, Form: ExtFormNarrow, Size: extSizeBHSD, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: RADDHNB (narrowing vectors, bottom) as ZRADDHNB; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2_INSN raddhnb"},
	{Name: "ZRADDHNT", Summary: "Add narrow high with rounding, top half destination",
		Word: 0x45206c00, Form: ExtFormNarrow, Size: extSizeBHSD, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: RADDHNT (narrowing vectors, top) as ZRADDHNT; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2_INSN raddhnt"},
	{Name: "ZRSUBHNB", Summary: "Subtract narrow high with rounding, bottom half destination",
		Word: 0x45207800, Form: ExtFormNarrow, Size: extSizeBHSD, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: RSUBHNB (narrowing vectors, bottom) as ZRSUBHNB; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2_INSN rsubhnb"},
	{Name: "ZRSUBHNT", Summary: "Subtract narrow high with rounding, top half destination",
		Word: 0x45207c00, Form: ExtFormNarrow, Size: extSizeBHSD, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: RSUBHNT (narrowing vectors, top) as ZRSUBHNT; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2_INSN rsubhnt"},
	{Name: "ZSUBHNB", Summary: "Subtract narrow high, bottom half destination",
		Word: 0x45207000, Form: ExtFormNarrow, Size: extSizeBHSD, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: SUBHNB (narrowing vectors, bottom) as ZSUBHNB; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2_INSN subhnb"},
	{Name: "ZSUBHNT", Summary: "Subtract narrow high, top half destination",
		Word: 0x45207400, Form: ExtFormNarrow, Size: extSizeBHSD, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: SUBHNT (narrowing vectors, top) as ZSUBHNT; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2_INSN subhnt"},

	// --- the SVE2.1 pairwise and quadword-reduction families ------------------
	//
	// ADDP sums the halves of two vectors pairwise under a governing
	// predicate, ADDPT the top halves of 128-bit pairs (predicated and
	// unpredicated), and the QV class reduces a quadword vector into a
	// scalable accumulator.  The QV vector operand carries the counted
	// quadword spelling the corpus writes, V5.S4 and friends.  The ADDP
	// row is not a wave either: binutils-gdb 2.46.1 lays it under
	// SVE2_INSNC addp, the FEAT_SVE2 gate, and the Ref names it.  The PT
	// family (ADDPT and SUBPT both spellings, MLAPT the multiply-
	// accumulate and MADPT the multiply-add, every form locked to .D)
	// carries the partitioned pointer arithmetic gate, not an SVE wave:
	// binutils-gdb 2.46.1 lays all six rows under CPA_SVE_INSNC, the
	// FEAT_CPA gate, and each Ref names it.  Provenance for the rest as
	// above: the toolchain encoding table and its generated corpus, both
	// produced from Arm's official ISA description, and the golden test
	// pins every corpus line of each class.
	{Name: "ZADDP", Summary: "Add vector halves pairwise, merging",
		Word: 0x4411a000, Form: ExtFormZPredicatedSource, Size: extSizeBHSD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: ADDP (predicated) as ZADDP; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2_INSNC addp"},
	{Name: "ZADDPT", Summary: "Add the top halves of 128-bit pairs, merging",
		Word: 0x04c40000, Form: ExtFormZPredicatedSource, Arr: ExtArrD, PgQual: ExtQualMerging, Feature: ExtFeatureCPA,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: ADDPT (predicated), FEAT_CPA; binutils-gdb 2.46.1 aarch64-tbl.h: CPA_SVE_INSNC addpt"},
	{Name: "ZADDPT", Summary: "Add the top halves of 128-bit pairs, unpredicated",
		Word: 0x04e00800, Form: ExtFormVectorsZm, Arr: ExtArrD, Feature: ExtFeatureCPA,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: ADDPT (unpredicated), FEAT_CPA; binutils-gdb 2.46.1 aarch64-tbl.h: CPA_SVE_INSNC addpt"},
	{Name: "ZMADPT", Summary: "Multiply-add the top halves of 128-bit pairs, .D locked",
		Word: 0x44c0d800, Form: ExtFormVectors, Arr: ExtArrD, Feature: ExtFeatureCPA,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: MADPT, FEAT_CPA; binutils-gdb 2.46.1 aarch64-tbl.h: CPA_SVE_INSNC madpt"},
	{Name: "ZMLAPT", Summary: "Multiply-long and accumulate the top halves of 128-bit pairs, .D locked",
		Word: 0x44c0d000, Form: ExtFormVectorsZm, Arr: ExtArrD, Feature: ExtFeatureCPA,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: MLAPT, FEAT_CPA; binutils-gdb 2.46.1 aarch64-tbl.h: CPA_SVE_INSNC mlapt"},
	{Name: "ZSUBPT", Summary: "Subtract the top halves of 128-bit pairs, merging",
		Word: 0x04c50000, Form: ExtFormZPredicatedSource, Arr: ExtArrD, PgQual: ExtQualMerging, Feature: ExtFeatureCPA,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: SUBPT (predicated), FEAT_CPA; binutils-gdb 2.46.1 aarch64-tbl.h: CPA_SVE_INSNC subpt"},
	{Name: "ZSUBPT", Summary: "Subtract the top halves of 128-bit pairs, unpredicated",
		Word: 0x04e00c00, Form: ExtFormVectorsZm, Arr: ExtArrD, Feature: ExtFeatureCPA,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: SUBPT (unpredicated), FEAT_CPA; binutils-gdb 2.46.1 aarch64-tbl.h: CPA_SVE_INSNC subpt"},
	{Name: "ZADDQV", Summary: "Add a quadword vector into a scalable accumulator",
		Word: 0x04052000, Form: ExtFormQuadReduce, Size: extSizeBHSD, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J SVE2.1: ZADDQV; inst_gen.go + arm64sveenc.s"},
	{Name: "ZANDQV", Summary: "And a quadword vector into a scalable accumulator",
		Word: 0x041e2000, Form: ExtFormQuadReduce, Size: extSizeBHSD, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J SVE2.1: ZANDQV; inst_gen.go + arm64sveenc.s"},
	{Name: "ZEORQV", Summary: "Exclusive-or a quadword vector into a scalable accumulator",
		Word: 0x041d2000, Form: ExtFormQuadReduce, Size: extSizeBHSD, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J SVE2.1: ZEORQV; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFADDQV", Summary: "Add floating-point a quadword vector into a scalable accumulator",
		Word: 0x6410a000, Form: ExtFormQuadReduce, Size: extSizeBHSD, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J SVE2.1: ZFADDQV; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFMAXNMQV", Summary: "Maximum number of a quadword vector into a scalable accumulator",
		Word: 0x6414a000, Form: ExtFormQuadReduce, Size: extSizeBHSD, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J SVE2.1: ZFMAXNMQV; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFMAXQV", Summary: "Maximum of a quadword vector into a scalable accumulator",
		Word: 0x6416a000, Form: ExtFormQuadReduce, Size: extSizeBHSD, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J SVE2.1: ZFMAXQV; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFMINNMQV", Summary: "Minimum number of a quadword vector into a scalable accumulator",
		Word: 0x6415a000, Form: ExtFormQuadReduce, Size: extSizeBHSD, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J SVE2.1: ZFMINNMQV; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFMINQV", Summary: "Minimum of a quadword vector into a scalable accumulator",
		Word: 0x6417a000, Form: ExtFormQuadReduce, Size: extSizeBHSD, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J SVE2.1: ZFMINQV; inst_gen.go + arm64sveenc.s"},
	{Name: "ZORQV", Summary: "Or a quadword vector into a scalable accumulator",
		Word: 0x041c2000, Form: ExtFormQuadReduce, Size: extSizeBHSD, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J SVE2.1: ZORQV; inst_gen.go + arm64sveenc.s"},
	{Name: "ZSMAXQV", Summary: "Signed maximum of a quadword vector into a scalable accumulator",
		Word: 0x040c2000, Form: ExtFormQuadReduce, Size: extSizeBHSD, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J SVE2.1: ZSMAXQV; inst_gen.go + arm64sveenc.s"},
	{Name: "ZSMINQV", Summary: "Signed minimum of a quadword vector into a scalable accumulator",
		Word: 0x040e2000, Form: ExtFormQuadReduce, Size: extSizeBHSD, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J SVE2.1: ZSMINQV; inst_gen.go + arm64sveenc.s"},
	{Name: "ZUMAXQV", Summary: "Unsigned maximum of a quadword vector into a scalable accumulator",
		Word: 0x040d2000, Form: ExtFormQuadReduce, Size: extSizeBHSD, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J SVE2.1: ZUMAXQV; inst_gen.go + arm64sveenc.s"},
	{Name: "ZUMINQV", Summary: "Unsigned minimum of a quadword vector into a scalable accumulator",
		Word: 0x040f2000, Form: ExtFormQuadReduce, Size: extSizeBHSD, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J SVE2.1: ZUMINQV; inst_gen.go + arm64sveenc.s"},

	// --- the SVE2 shift-by-vector family --------------------------------------
	//
	// The arithmetic, logical and rounding shift steps over a vector of
	// shift amounts: the predicated-source shapes share one arrangement,
	// and the wide three-vector shape takes its amounts from a double-width
	// vector locked to .D.  The shift-by-immediate shapes of the same
	// mnemonics ride the tsz:imm3 class, wired beside their own rows in
	// the immediate-shift wall below.  Provenance as
	// above: the toolchain encoding table and its generated corpus, both
	// produced from Arm's official ISA description, and the golden test
	// pins every corpus line of the covered shapes.
	{Name: "ZASR", Summary: "Shift right arithmetic by a vector, merging",
		Word: 0x04108000, Form: ExtFormZPredicatedSource, Size: extSizeBHSD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: ASR (predicated, merging) as ZASR; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSNC asr"},
	{Name: "ZASR", Summary: "Shift right arithmetic by a wide vector, unpredicated",
		Word: 0x04208000, Form: ExtFormShiftWide, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: ASR (immediate, unpredicated) as ZASR; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN asr"},
	{Name: "ZASRR", Summary: "Shift right arithmetic by a vector with rounding, merging",
		Word: 0x04148000, Form: ExtFormZPredicatedSource, Size: extSizeBHSD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: ASRR (predicated, merging) as ZASRR; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSNC asrr"},
	{Name: "ZLSL", Summary: "Shift left by a vector, merging",
		Word: 0x04138000, Form: ExtFormZPredicatedSource, Size: extSizeBHSD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: LSL (predicated, merging) as ZLSL; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSNC lsl"},
	{Name: "ZLSL", Summary: "Shift left by a wide vector, unpredicated",
		Word: 0x04208c00, Form: ExtFormShiftWide, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: LSL (immediate, unpredicated) as ZLSL; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN lsl"},
	{Name: "ZLSLR", Summary: "Shift left by a vector with rounding, merging",
		Word: 0x04178000, Form: ExtFormZPredicatedSource, Size: extSizeBHSD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: LSLR (predicated, merging) as ZLSLR; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSNC lslr"},
	{Name: "ZLSR", Summary: "Shift right logical by a vector, merging",
		Word: 0x04118000, Form: ExtFormZPredicatedSource, Size: extSizeBHSD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: LSR (predicated, merging) as ZLSR; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSNC lsr"},
	{Name: "ZLSR", Summary: "Shift right logical by a wide vector, unpredicated",
		Word: 0x04208400, Form: ExtFormShiftWide, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: LSR (immediate, unpredicated) as ZLSR; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN lsr"},
	{Name: "ZLSRR", Summary: "Shift right logical by a vector with rounding, merging",
		Word: 0x04158000, Form: ExtFormZPredicatedSource, Size: extSizeBHSD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: LSRR (predicated, merging) as ZLSRR; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSNC lsrr"},

	// --- the SVE2 three-source and bitwise combine families -------------------
	//
	// The three-source bitwise operations (EOR3, BCAX, BSL and its
	// complements, NBSL) locked to quadwords, and the two-vector combines
	// over a free arrangement (BDEP, BEXT, BGRP, EORBT, EORTB).  Provenance
	// as above: the toolchain encoding table and its generated corpus, both
	// produced from Arm's official ISA description, and the golden test
	// pins every corpus line of the family.  The XAR rotate rides the
	// tsz:imm3 immediate class beside the other shift immediates, wired
	// in the immediate-shift wall below.
	{Name: "ZBCAX", Summary: "Broadcast-complement and exclusive-or three sources, .D locked",
		Word: 0x04603800, Form: ExtFormThreeSource, Arr: ExtArrD, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: ZBCAX; inst_gen.go + arm64sveenc.s"},
	{Name: "ZBDEP", Summary: "Deposite bit particles from adjacent pairs",
		Word: 0x4500b400, Form: ExtFormVectorsZm, Size: extSizeBHSD, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: ZBDEP; inst_gen.go + arm64sveenc.s"},
	{Name: "ZBEXT", Summary: "Extract bit particles from adjacent pairs",
		Word: 0x4500b000, Form: ExtFormVectorsZm, Size: extSizeBHSD, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: ZBEXT; inst_gen.go + arm64sveenc.s"},
	{Name: "ZBGRP", Summary: "Group bit particles from adjacent pairs",
		Word: 0x4500b800, Form: ExtFormVectorsZm, Size: extSizeBHSD, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: ZBGRP; inst_gen.go + arm64sveenc.s"},
	{Name: "ZBSL", Summary: "Bitwise select three sources, .D locked",
		Word: 0x04203c00, Form: ExtFormThreeSource, Arr: ExtArrD, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: ZBSL; inst_gen.go + arm64sveenc.s"},
	{Name: "ZBSL1N", Summary: "Bitwise select with first source inverted, .D locked",
		Word: 0x04603c00, Form: ExtFormThreeSource, Arr: ExtArrD, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: ZBSL1N; inst_gen.go + arm64sveenc.s"},
	{Name: "ZBSL2N", Summary: "Bitwise select with second source inverted, .D locked",
		Word: 0x04a03c00, Form: ExtFormThreeSource, Arr: ExtArrD, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: ZBSL2N; inst_gen.go + arm64sveenc.s"},
	{Name: "ZEOR3", Summary: "Exclusive-or three sources, .D locked",
		Word: 0x04203800, Form: ExtFormThreeSource, Arr: ExtArrD, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: ZEOR3; inst_gen.go + arm64sveenc.s"},
	{Name: "ZEORBT", Summary: "Exclusive-or bottom of one source with top of the other",
		Word: 0x45009000, Form: ExtFormVectorsZm, Size: extSizeBHSD, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: ZEORBT; inst_gen.go + arm64sveenc.s"},
	{Name: "ZEORTB", Summary: "Exclusive-or top of one source with bottom of the other",
		Word: 0x45009400, Form: ExtFormVectorsZm, Size: extSizeBHSD, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: ZEORTB; inst_gen.go + arm64sveenc.s"},
	{Name: "ZNBSL", Summary: "Bitwise select with negated result, .D locked",
		Word: 0x04e03c00, Form: ExtFormThreeSource, Arr: ExtArrD, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: ZNBSL; inst_gen.go + arm64sveenc.s"},

	// --- the SVE2 BFloat16 arithmetic core ------------------------------------
	//
	// The two-shape arithmetic (ADD, MAX, MAXNM, MIN, MINNM, MUL, SUB)
	// over halfwords only: the predicated-source and unpredicated
	// three-vector spellings, the clamp over the unpredicated shape, and
	// the B-to-H conversions of the F1CVT and F2CVT pairs.  The dot
	// products, the lengthened multiplies and the govern-predicate
	// converts of the same family ride their own blocks further down.
	// Provenance as above: the toolchain encoding table and its generated
	// corpus, both produced from Arm's official ISA description, and the
	// golden test pins every corpus line of the covered classes.
	{Name: "ZBF1CVT", Summary: "Convert BFloat16 pairs from bytes to halfwords, bottom",
		Word: 0x65083800, Form: ExtFormZUnpack, Arr: ExtArrH, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: ZBF1CVT; inst_gen.go + arm64sveenc.s"},
	{Name: "ZBF1CVTLT", Summary: "Convert BFloat16 pairs from bytes to halfwords, bottom, no rounding",
		Word: 0x65093800, Form: ExtFormZUnpack, Arr: ExtArrH, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: ZBF1CVTLT; inst_gen.go + arm64sveenc.s"},
	{Name: "ZBF2CVT", Summary: "Convert BFloat16 pairs from bytes to halfwords, top",
		Word: 0x65083c00, Form: ExtFormZUnpack, Arr: ExtArrH, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: ZBF2CVT; inst_gen.go + arm64sveenc.s"},
	{Name: "ZBF2CVTLT", Summary: "Convert BFloat16 pairs from bytes to halfwords, top, no rounding",
		Word: 0x65093c00, Form: ExtFormZUnpack, Arr: ExtArrH, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: ZBF2CVTLT; inst_gen.go + arm64sveenc.s"},
	{Name: "ZF1CVT", Summary: "Convert FP8 byte pairs to halfwords, bottom",
		Word: 0x65083000, Form: ExtFormZUnpack, Arr: ExtArrH, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: F1CVT; inst_gen.go + arm64sveenc.s"},
	{Name: "ZF1CVTLT", Summary: "Convert FP8 byte pairs to halfwords, bottom, no rounding",
		Word: 0x65093000, Form: ExtFormZUnpack, Arr: ExtArrH, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: F1CVTLT; inst_gen.go + arm64sveenc.s"},
	{Name: "ZF2CVT", Summary: "Convert FP8 byte pairs to halfwords, top",
		Word: 0x65083400, Form: ExtFormZUnpack, Arr: ExtArrH, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: F2CVT; inst_gen.go + arm64sveenc.s"},
	{Name: "ZF2CVTLT", Summary: "Convert FP8 byte pairs to halfwords, top, no rounding",
		Word: 0x65093400, Form: ExtFormZUnpack, Arr: ExtArrH, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: F2CVTLT; inst_gen.go + arm64sveenc.s"},
	{Name: "ZBFADD", Summary: "Add BFloat16 halfwords, merging",
		Word: 0x65008000, Form: ExtFormZPredicatedSource, Arr: ExtArrH, PgQual: ExtQualMerging, Feature: ExtFeatureBFloat16,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: BFADD (predicated, merging), FEAT_SVE_B16B16 as ZBFADD; binutils-gdb 2.46.1 aarch64-tbl.h: B16B16_SVE2_INSNC bfadd"},
	{Name: "ZBFADD", Summary: "Add BFloat16 halfwords, unpredicated",
		Word: 0x65000000, Form: ExtFormVectorsZm, Arr: ExtArrH, Feature: ExtFeatureBFloat16,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: BFADD (vectors, unpredicated), FEAT_SVE_B16B16 as ZBFADD; binutils-gdb 2.46.1 aarch64-tbl.h: B16B16_SVE2_INSN bfadd"},
	{Name: "ZBFCLAMP", Summary: "Clamp BFloat16 halfwords between bounds, unpredicated",
		Word: 0x64202400, Form: ExtFormVectorsZm, Arr: ExtArrH, Feature: ExtFeatureBFloat16,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: BFCLAMP (vectors, unpredicated), FEAT_SVE_B16B16 as ZBFCLAMP; binutils-gdb 2.46.1 aarch64-tbl.h: B16B16_SVE2_INSNC bfclamp"},
	{Name: "ZBFMAX", Summary: "Maximum of BFloat16 halfwords, merging",
		Word: 0x65068000, Form: ExtFormZPredicatedSource, Arr: ExtArrH, PgQual: ExtQualMerging, Feature: ExtFeatureBFloat16,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: BFMAX (predicated, merging), FEAT_SVE_B16B16 as ZBFMAX; binutils-gdb 2.46.1 aarch64-tbl.h: B16B16_SVE2_INSNC bfmax"},
	{Name: "ZBFMAXNM", Summary: "Maximum number of BFloat16 halfwords, merging",
		Word: 0x65048000, Form: ExtFormZPredicatedSource, Arr: ExtArrH, PgQual: ExtQualMerging, Feature: ExtFeatureBFloat16,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: BFMAXNM (predicated, merging), FEAT_SVE_B16B16 as ZBFMAXNM; binutils-gdb 2.46.1 aarch64-tbl.h: B16B16_SVE2_INSNC bfmaxnm"},
	{Name: "ZBFMIN", Summary: "Minimum of BFloat16 halfwords, merging",
		Word: 0x65078000, Form: ExtFormZPredicatedSource, Arr: ExtArrH, PgQual: ExtQualMerging, Feature: ExtFeatureBFloat16,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: BFMIN (predicated, merging), FEAT_SVE_B16B16 as ZBFMIN; binutils-gdb 2.46.1 aarch64-tbl.h: B16B16_SVE2_INSNC bfmin"},
	{Name: "ZBFMINNM", Summary: "Minimum number of BFloat16 halfwords, merging",
		Word: 0x65058000, Form: ExtFormZPredicatedSource, Arr: ExtArrH, PgQual: ExtQualMerging, Feature: ExtFeatureBFloat16,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: BFMINNM (predicated, merging), FEAT_SVE_B16B16 as ZBFMINNM; binutils-gdb 2.46.1 aarch64-tbl.h: B16B16_SVE2_INSNC bfminnm"},
	{Name: "ZBFMUL", Summary: "Multiply BFloat16 halfwords, merging",
		Word: 0x65028000, Form: ExtFormZPredicatedSource, Arr: ExtArrH, PgQual: ExtQualMerging, Feature: ExtFeatureBFloat16,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: BFMUL (predicated, merging), FEAT_SVE_B16B16 as ZBFMUL; binutils-gdb 2.46.1 aarch64-tbl.h: B16B16_SVE2_INSNC bfmul"},
	{Name: "ZBFMUL", Summary: "Multiply BFloat16 halfwords, unpredicated",
		Word: 0x65000800, Form: ExtFormVectorsZm, Arr: ExtArrH, Feature: ExtFeatureBFloat16,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: BFMUL (vectors, unpredicated), FEAT_SVE_B16B16 as ZBFMUL; binutils-gdb 2.46.1 aarch64-tbl.h: B16B16_SVE2_INSN bfmul"},
	{Name: "ZBFSUB", Summary: "Subtract BFloat16 halfwords, merging",
		Word: 0x65018000, Form: ExtFormZPredicatedSource, Arr: ExtArrH, PgQual: ExtQualMerging, Feature: ExtFeatureBFloat16,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: BFSUB (predicated, merging), FEAT_SVE_B16B16 as ZBFSUB; binutils-gdb 2.46.1 aarch64-tbl.h: B16B16_SVE2_INSNC bfsub"},
	{Name: "ZBFSUB", Summary: "Subtract BFloat16 halfwords, unpredicated",
		Word: 0x65000400, Form: ExtFormVectorsZm, Arr: ExtArrH, Feature: ExtFeatureBFloat16,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: BFSUB (vectors, unpredicated), FEAT_SVE_B16B16 as ZBFSUB; binutils-gdb 2.46.1 aarch64-tbl.h: B16B16_SVE2_INSN bfsub"},
	{Name: "ZBFCVT", Summary: "Convert single-precision words to BFloat16 halfwords, merging",
		Word: 0x658aa000, Form: ExtFormConvert, PgQual: ExtQualMerging, Feature: ExtFeatureBFloat16,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: BFCVT (predicated, merging), FEAT_BF16 as ZBFCVT; binutils-gdb 2.46.1 aarch64-tbl.h: BFLOAT16_SVE_INSNC bfcvt"},
	{Name: "ZBFCVT", Summary: "Convert single-precision words to BFloat16 halfwords, zeroing",
		Word: 0x649ac000, Form: ExtFormConvert, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: BFCVT (predicated, zeroing) as ZBFCVT; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p2_SME2p2_INSN bfcvt"},
	{Name: "ZBFCVTNT", Summary: "Convert single-precision words to BFloat16 halfwords in the odd elements, even ones unchanged, merging",
		Word: 0x648aa000, Form: ExtFormConvert, PgQual: ExtQualMerging, Feature: ExtFeatureBFloat16,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: BFCVTNT (predicated, merging), FEAT_BF16 as ZBFCVTNT; binutils-gdb 2.46.1 aarch64-tbl.h: BFLOAT16_SVE_INSNC bfcvtnt"},
	{Name: "ZBFCVTNT", Summary: "Convert single-precision words to BFloat16 halfwords in the odd elements, zeroing",
		Word: 0x6482a000, Form: ExtFormConvert, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: BFCVTNT (predicated, zeroing) as ZBFCVTNT; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p2_SME2p2_INSN bfcvtnt"},
	{Name: "ZBFDOT", Summary: "Dot product of BFloat16 pairs into words",
		Word: 0x64608000, Form: ExtFormLongMul, Arr: ExtArrH, Feature: ExtFeatureBFloat16,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: BFDOT (vectors), FEAT_BF16; binutils-gdb 2.46.1 aarch64-tbl.h: BFLOAT16_SVE_INSNC bfdot"},
	// The published table lays 0x65200000 twice: B16B16_SVE2_INSNC bfmla
	// fixes the size field (mask 0xffe0e000) to the halfword arrangement,
	// while _SVE_INSNC fmla carries the predicated SVE multiply-add whose
	// base word is identical.  The row here locks every vector operand to
	// .H through ExtFormMulPred and bakes the size field as 01 into the
	// word, so it carries the B16B16 (BF16) form, not the SVE alias: the
	// tag is bf16 and the Ref names both gate macros, the alias included.
	{Name: "ZBFMLA", Summary: "Multiply-accumulate BFloat16 halfwords, merging",
		Word: 0x65200000, Form: ExtFormMulPred, Feature: ExtFeatureBFloat16,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: BFMLA (predicated), FEAT_SVE_B16B16; binutils-gdb 2.46.1 aarch64-tbl.h: B16B16_SVE2_INSNC bfmla, _SVE_INSNC fmla alias"},
	{Name: "ZBFMLALB", Summary: "Lengthened multiply-accumulate of BFloat16 halfwords, bottom",
		Word: 0x64e08000, Form: ExtFormLongMul, Arr: ExtArrH, Feature: ExtFeatureBFloat16,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: BFMLALB (lengthened vectors), FEAT_BF16 as ZBFMLALB; binutils-gdb 2.46.1 aarch64-tbl.h: BFLOAT16_SVE_INSNC bfmlalb"},
	{Name: "ZBFMLALT", Summary: "Lengthened multiply-accumulate of BFloat16 halfwords, top",
		Word: 0x64e08400, Form: ExtFormLongMul, Arr: ExtArrH, Feature: ExtFeatureBFloat16,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: BFMLALT (lengthened vectors), FEAT_BF16 as ZBFMLALT; binutils-gdb 2.46.1 aarch64-tbl.h: BFLOAT16_SVE_INSNC bfmlalt"},
	{Name: "ZBFMLS", Summary: "Multiply-subtract BFloat16 halfwords, merging",
		Word: 0x65202000, Form: ExtFormMulPred, Feature: ExtFeatureBFloat16,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: BFMLS (predicated), FEAT_SVE_B16B16 as ZBFMLS; binutils-gdb 2.46.1 aarch64-tbl.h: B16B16_SVE2_INSNC bfmls"},
	{Name: "ZBFMLSLB", Summary: "Lengthened multiply-subtract of BFloat16 halfwords, bottom",
		Word: 0x64e0a000, Form: ExtFormLongMul, Arr: ExtArrH, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: BFMLSLB (lengthened vectors) as ZBFMLSLB; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p1_SME2_INSNC bfmlslb"},
	{Name: "ZBFMLSLT", Summary: "Lengthened multiply-subtract of BFloat16 halfwords, top",
		Word: 0x64e0a400, Form: ExtFormLongMul, Arr: ExtArrH, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: BFMLSLT (lengthened vectors) as ZBFMLSLT; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p1_SME2_INSNC bfmlslt"},
	{Name: "ZBFMMLA", Summary: "Matrix multiply-accumulate of BFloat16 halfwords",
		Word: 0x6460e400, Form: ExtFormLongMul, Arr: ExtArrH, Feature: ExtFeatureBFloat16,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: BFMMLA (lengthened vectors), FEAT_BF16 as ZBFMMLA; binutils-gdb 2.46.1 aarch64-tbl.h: BFLOAT16_SVE_INSNC bfmmla"},
	{Name: "ZBFSCALE", Summary: "Scale BFloat16 halfwords by a power of two, merging",
		Word: 0x65098000, Form: ExtFormZPredicatedSource, Arr: ExtArrH, PgQual: ExtQualMerging, Feature: ExtFeatureBFloat16,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: BFSCALE (predicated), FEAT_SVE_BFSCALE; binutils-gdb 2.46.1 aarch64-tbl.h: SVE_BFSCALE_INSN bfscale"},

	// --- the SVE2.1 last-active and compare families --------------------------
	//
	// The conditionally-extract-last-active-element vector shape and the
	// compares to a predicate destination, in their shared-arrangement and
	// wide spellings; the register-destination shapes of CLASTA and CLASTB
	// ride inside this block, and the immediate compares sit with the
	// other SVE2.1 immediates below.  The wide spellings of CMPLE, CMPLO,
	// CMPLS and CMPLT have no corpus line: the toolchain's table carries
	// only six of the ten condition codes there.  Their rows quote Arm's
	// C8.2.107 CMP<cc> (wide elements) and are byte-checked against the
	// published binutils-gdb 2.46.1 aarch64 table, the same two sources
	// the toolchain itself is generated from.  Both spellings of the
	// compares belong to FEAT_SVE, not to SVE2: the DDI decodes C8.2.107
	// CMP<cc> (wide elements) and C8.2.108 CMP<cc> (vectors) with the
	// condition `!IsFeatureImplemented(FEAT_SVE) &&
	// !IsFeatureImplemented(FEAT_SME)`, and the binutils table lists both
	// rows in its SVE instructions section; the original SVE supplement
	// already carries the vector shape.  The feature labels below follow
	// that evidence, the earlier sve2 label having been the drift.  The
	// reversed codes LE, LO, LS and LT ride the greater-side twins' vector
	// words with the sources crossed, the DDI's own
	// `CMPLS <Pd>.<T>, <Pg>/Z, <Zm>.<T>, <Zn>.<T>` aliasing spelled by the
	// Swap rows at the foot of the family.  Provenance as above: the golden
	// test pins every corpus line of the covered classes.
	{Name: "ZCLASTA", Summary: "Conditionally extract the last active element, vector to vector",
		Word: 0x05288000, Form: ExtFormZPredicatedSource, Size: extSizeBHSD, PgQual: ExtQualNone, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: CLASTA (predicated) as ZCLASTA; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSNC clasta"},
	{Name: "ZCLASTA", Summary: "Conditionally extract the last active element into a general register",
		Word: 0x05f0a000, Form: ExtFormCLastScalarR, Arr: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: CLASTA (scalar) as ZCLASTA; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN clasta"},
	{Name: "ZCLASTAW", Summary: "Conditionally extract the last active element into a W general register",
		Word: 0x0530a000, Form: ExtFormCLastScalarR, Size: extSizeBHSD, Arrs: extArrsBHS, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: CLASTA (scalar) as ZCLASTAW; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN clasta"},
	{Name: "ZCLASTAB", Summary: "Conditionally extract the last active byte into a SIMD register",
		Word: 0x052a8000, Form: ExtFormCLastScalarV, Arr: ExtArrB, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: CLASTA (SIMD&FP scalar) as ZCLASTAB; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN clasta"},
	{Name: "ZCLASTAH", Summary: "Conditionally extract the last active halfword into a SIMD register",
		Word: 0x056a8000, Form: ExtFormCLastScalarV, Arr: ExtArrH, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: CLASTA (SIMD&FP scalar) as ZCLASTAH; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN clasta"},
	{Name: "ZCLASTAS", Summary: "Conditionally extract the last active word into a SIMD register",
		Word: 0x05aa8000, Form: ExtFormCLastScalarV, Arr: ExtArrS, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: CLASTA (SIMD&FP scalar) as ZCLASTAS; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN clasta"},
	{Name: "ZCLASTAD", Summary: "Conditionally extract the last active doubleword into a SIMD register",
		Word: 0x05ea8000, Form: ExtFormCLastScalarV, Arr: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: CLASTA (SIMD&FP scalar) as ZCLASTAD; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN clasta"},
	{Name: "ZCLASTB", Summary: "Conditionally extract the last active element from the bottom, vector to vector",
		Word: 0x05298000, Form: ExtFormZPredicatedSource, Size: extSizeBHSD, PgQual: ExtQualNone, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: CLASTB (predicated) as ZCLASTB; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSNC clastb"},
	{Name: "ZCLASTB", Summary: "Conditionally extract the last active element from the bottom into a general register",
		Word: 0x05f1a000, Form: ExtFormCLastScalarR, Arr: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: CLASTB (scalar) as ZCLASTB; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN clastb"},
	{Name: "ZCLASTBW", Summary: "Conditionally extract the last active element from the bottom into a W general register",
		Word: 0x0531a000, Form: ExtFormCLastScalarR, Size: extSizeBHSD, Arrs: extArrsBHS, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: CLASTB (scalar) as ZCLASTBW; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN clastb"},
	{Name: "ZCLASTBB", Summary: "Conditionally extract the last active byte from the bottom into a SIMD register",
		Word: 0x052b8000, Form: ExtFormCLastScalarV, Arr: ExtArrB, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: CLASTB (SIMD&FP scalar) as ZCLASTBB; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN clastb"},
	{Name: "ZCLASTBH", Summary: "Conditionally extract the last active halfword from the bottom into a SIMD register",
		Word: 0x056b8000, Form: ExtFormCLastScalarV, Arr: ExtArrH, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: CLASTB (SIMD&FP scalar) as ZCLASTBH; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN clastb"},
	{Name: "ZCLASTBS", Summary: "Conditionally extract the last active word from the bottom into a SIMD register",
		Word: 0x05ab8000, Form: ExtFormCLastScalarV, Arr: ExtArrS, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: CLASTB (SIMD&FP scalar) as ZCLASTBS; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN clastb"},
	{Name: "ZCLASTBD", Summary: "Conditionally extract the last active doubleword from the bottom into a SIMD register",
		Word: 0x05eb8000, Form: ExtFormCLastScalarV, Arr: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: CLASTB (SIMD&FP scalar) as ZCLASTBD; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN clastb"},
	{Name: "ZCMPEQ", Summary: "Compare equal, writing a zeroing predicate",
		Word: 0x2400a000, Form: ExtFormCompare, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2.108 CMP<cc> (vectors): CMPEQ; inst_gen.go + arm64sveenc.s"},
	{Name: "ZCMPEQ", Summary: "Compare equal against wide magnitudes, writing a zeroing predicate",
		Word: 0x24002000, Form: ExtFormCompareWide, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2.107 CMP<cc> (wide elements): CMPEQ; inst_gen.go + arm64sveenc.s"},
	{Name: "ZCMPGE", Summary: "Compare greater or equal signed, writing a zeroing predicate",
		Word: 0x24008000, Form: ExtFormCompare, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2.108 CMP<cc> (vectors): CMPGE; inst_gen.go + arm64sveenc.s"},
	{Name: "ZCMPGE", Summary: "Compare greater or equal signed against wide magnitudes, writing a zeroing predicate",
		Word: 0x24004000, Form: ExtFormCompareWide, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2.107 CMP<cc> (wide elements): CMPGE; inst_gen.go + arm64sveenc.s"},
	{Name: "ZCMPGT", Summary: "Compare greater signed, writing a zeroing predicate",
		Word: 0x24008010, Form: ExtFormCompare, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2.108 CMP<cc> (vectors): CMPGT; inst_gen.go + arm64sveenc.s"},
	{Name: "ZCMPGT", Summary: "Compare greater signed against wide magnitudes, writing a zeroing predicate",
		Word: 0x24004010, Form: ExtFormCompareWide, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2.107 CMP<cc> (wide elements): CMPGT; inst_gen.go + arm64sveenc.s"},
	{Name: "ZCMPHI", Summary: "Compare higher unsigned, writing a zeroing predicate",
		Word: 0x24000010, Form: ExtFormCompare, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2.108 CMP<cc> (vectors): CMPHI; inst_gen.go + arm64sveenc.s"},
	{Name: "ZCMPHI", Summary: "Compare higher unsigned against wide magnitudes, writing a zeroing predicate",
		Word: 0x2400c010, Form: ExtFormCompareWide, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2.107 CMP<cc> (wide elements): CMPHI; inst_gen.go + arm64sveenc.s"},
	{Name: "ZCMPHS", Summary: "Compare higher or same unsigned, writing a zeroing predicate",
		Word: 0x24000000, Form: ExtFormCompare, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2.108 CMP<cc> (vectors): CMPHS; inst_gen.go + arm64sveenc.s"},
	{Name: "ZCMPHS", Summary: "Compare higher or same unsigned against wide magnitudes, writing a zeroing predicate",
		Word: 0x2400c000, Form: ExtFormCompareWide, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2.107 CMP<cc> (wide elements): CMPHS; inst_gen.go + arm64sveenc.s"},
	{Name: "ZCMPLE", Summary: "Compare less or equal signed against wide magnitudes, writing a zeroing predicate",
		Word: 0x24006010, Form: ExtFormCompareWide, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: CMP<cc> (wide elements): CMPLE; binutils-gdb 2.46.1 aarch64-tbl.h"},
	{Name: "ZCMPLO", Summary: "Compare lower unsigned against wide magnitudes, writing a zeroing predicate",
		Word: 0x2400e000, Form: ExtFormCompareWide, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: CMP<cc> (wide elements): CMPLO; binutils-gdb 2.46.1 aarch64-tbl.h"},
	{Name: "ZCMPLS", Summary: "Compare lower or same unsigned against wide magnitudes, writing a zeroing predicate",
		Word: 0x2400e010, Form: ExtFormCompareWide, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: CMP<cc> (wide elements): CMPLS; binutils-gdb 2.46.1 aarch64-tbl.h"},
	{Name: "ZCMPLT", Summary: "Compare less signed against wide magnitudes, writing a zeroing predicate",
		Word: 0x24006000, Form: ExtFormCompareWide, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: CMP<cc> (wide elements): CMPLT; binutils-gdb 2.46.1 aarch64-tbl.h"},
	{Name: "ZCMPNE", Summary: "Compare not equal, writing a zeroing predicate",
		Word: 0x2400a010, Form: ExtFormCompare, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2.108 CMP<cc> (vectors): CMPNE; inst_gen.go + arm64sveenc.s"},
	{Name: "ZCMPNE", Summary: "Compare not equal against wide magnitudes, writing a zeroing predicate",
		Word: 0x24002010, Form: ExtFormCompareWide, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2.107 CMP<cc> (wide elements): CMPNE; inst_gen.go + arm64sveenc.s"},

	// The four vector aliases of the reversed condition codes.  CMPLE,
	// CMPLT, CMPLO and CMPLS spell no word of their own in the vector
	// shape: a <= b is b >= a, so each rides its greater-side twin's word
	// with the two sources crossed, the toolchain's table carrying them as
	// the F_ALIAS pseudo rows over CMPGE's 0x24008000, CMPGT's 0x24008010,
	// CMPHI's 0x24000010 and CMPHS's 0x24000000 (CMPEQ and CMPNE are
	// symmetric and need none).  The Swap flag is what the encoder applies
	// on these rows alone; the decoder never reaches them, because the
	// earlier twin matches every word they could produce first and renders
	// the canonical spelling, which says the same comparison outright.
	{Name: "ZCMPLE", Summary: "Compare less or equal signed, writing a zeroing predicate",
		Word: 0x24008000, Form: ExtFormCompare, Size: extSizeBHSD, Feature: ExtFeatureSVE, Swap: true,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: CMP<cc> (vector): CMPLE; binutils-gdb 2.46.1 aarch64-tbl.h: F_ALIAS of CMPGE (vector)"},
	{Name: "ZCMPLT", Summary: "Compare less signed, writing a zeroing predicate",
		Word: 0x24008010, Form: ExtFormCompare, Size: extSizeBHSD, Feature: ExtFeatureSVE, Swap: true,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: CMP<cc> (vector): CMPLT; binutils-gdb 2.46.1 aarch64-tbl.h: F_ALIAS of CMPGT (vector)"},
	{Name: "ZCMPLO", Summary: "Compare lower unsigned, writing a zeroing predicate",
		Word: 0x24000010, Form: ExtFormCompare, Size: extSizeBHSD, Feature: ExtFeatureSVE, Swap: true,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: CMP<cc> (vector): CMPLO; binutils-gdb 2.46.1 aarch64-tbl.h: F_ALIAS of CMPHI (vector)"},
	{Name: "ZCMPLS", Summary: "Compare lower or same unsigned, writing a zeroing predicate",
		Word: 0x24000000, Form: ExtFormCompare, Size: extSizeBHSD, Feature: ExtFeatureSVE, Swap: true,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: CMP<cc> (vector): CMPLS; binutils-gdb 2.46.1 aarch64-tbl.h: F_ALIAS of CMPHS (vector)"},

	// --- the vector-length arithmetic pseudo group ----------------------------
	//
	// ADDVL, ADDPL and RDVL over the signed imm6 multiple of the vector
	// length or the parameter register.  Provenance as above: the toolchain
	// encoding table and its generated corpus, both produced from Arm's
	// official ISA description, and the golden test pins every corpus line
	// of the family.
	{Name: "ADDPL", Summary: "Add a signed multiple of the parameter register count to a register",
		Word: 0x04605000, Form: ExtFormVLArith, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: ADDPL; inst_gen.go + arm64sveenc.s"},
	{Name: "ADDVL", Summary: "Add a signed multiple of the vector length to a register",
		Word: 0x04205000, Form: ExtFormVLArith, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: ADDVL; inst_gen.go + arm64sveenc.s"},
	{Name: "RDVL", Summary: "Read the vector length multiplied by a signed immediate",
		Word: 0x04bf5000, Form: ExtFormVLRead, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: RDVL; inst_gen.go + arm64sveenc.s"},
	// --- the SVE multiple-structure loads and stores --------------------------
	//
	// The two-, three- and four-register list loads and stores over the
	// two-general-register addressing mode, the shift scaling the base by
	// the list element size.  The list operand carries consecutive
	// registers under one arrangement; the encoding takes the first alone
	// and the conversion validates the rest against the instruction's own
	// digit.  The MUL VL immediate-offset variant of the same shapes rides
	// its own rows further down.  Provenance as above: the toolchain
	// encoding table and its generated corpus, both produced from Arm's
	// official ISA description.
	{Name: "ZLD2B", Summary: "Load 2 scalable vector registers, .B list",
		Word: 0xa420c000, Form: ExtFormSveLoad, SveMode: ExtMemPair, SveShift: 0, Arr: ExtArrB, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: ZLD2B (multiple structures); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD2D", Summary: "Load 2 scalable vector registers, .D list",
		Word: 0xa5a0c000, Form: ExtFormSveLoad, SveMode: ExtMemPair, SveShift: 3, Arr: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: ZLD2D (multiple structures); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD2H", Summary: "Load 2 scalable vector registers, .H list",
		Word: 0xa4a0c000, Form: ExtFormSveLoad, SveMode: ExtMemPair, SveShift: 1, Arr: ExtArrH, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: ZLD2H (multiple structures); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD2Q", Summary: "Load 2 scalable vector registers, .Q list",
		Word: 0xa4a08000, Form: ExtFormSveLoad, SveMode: ExtMemPair, SveShift: 4, Arr: ExtArrQ, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: LD2Q (scalar plus register, scaled) as ZLD2Q; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p1_SME2p1_INSN ld2q"},
	{Name: "ZLD2W", Summary: "Load 2 scalable vector registers, .W list",
		Word: 0xa520c000, Form: ExtFormSveLoad, SveMode: ExtMemPair, SveShift: 2, Arr: ExtArrS, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: ZLD2W (multiple structures); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD3B", Summary: "Load 3 scalable vector registers, .B list",
		Word: 0xa440c000, Form: ExtFormSveLoad, SveMode: ExtMemPair, SveShift: 0, Arr: ExtArrB, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: ZLD3B (multiple structures); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD3D", Summary: "Load 3 scalable vector registers, .D list",
		Word: 0xa5c0c000, Form: ExtFormSveLoad, SveMode: ExtMemPair, SveShift: 3, Arr: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: ZLD3D (multiple structures); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD3H", Summary: "Load 3 scalable vector registers, .H list",
		Word: 0xa4c0c000, Form: ExtFormSveLoad, SveMode: ExtMemPair, SveShift: 1, Arr: ExtArrH, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: ZLD3H (multiple structures); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD3Q", Summary: "Load 3 scalable vector registers, .Q list",
		Word: 0xa5208000, Form: ExtFormSveLoad, SveMode: ExtMemPair, SveShift: 4, Arr: ExtArrQ, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: LD3Q (scalar plus register, scaled) as ZLD3Q; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p1_SME2p1_INSN ld3q"},
	{Name: "ZLD3W", Summary: "Load 3 scalable vector registers, .W list",
		Word: 0xa540c000, Form: ExtFormSveLoad, SveMode: ExtMemPair, SveShift: 2, Arr: ExtArrS, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: ZLD3W (multiple structures); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD4B", Summary: "Load 4 scalable vector registers, .B list",
		Word: 0xa460c000, Form: ExtFormSveLoad, SveMode: ExtMemPair, SveShift: 0, Arr: ExtArrB, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: ZLD4B (multiple structures); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD4D", Summary: "Load 4 scalable vector registers, .D list",
		Word: 0xa5e0c000, Form: ExtFormSveLoad, SveMode: ExtMemPair, SveShift: 3, Arr: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: ZLD4D (multiple structures); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD4H", Summary: "Load 4 scalable vector registers, .H list",
		Word: 0xa4e0c000, Form: ExtFormSveLoad, SveMode: ExtMemPair, SveShift: 1, Arr: ExtArrH, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: ZLD4H (multiple structures); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD4Q", Summary: "Load 4 scalable vector registers, .Q list",
		Word: 0xa5a08000, Form: ExtFormSveLoad, SveMode: ExtMemPair, SveShift: 4, Arr: ExtArrQ, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: LD4Q (scalar plus register, scaled) as ZLD4Q; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p1_SME2p1_INSN ld4q"},
	{Name: "ZLD4W", Summary: "Load 4 scalable vector registers, .W list",
		Word: 0xa560c000, Form: ExtFormSveLoad, SveMode: ExtMemPair, SveShift: 2, Arr: ExtArrS, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: ZLD4W (multiple structures); inst_gen.go + arm64sveenc.s"},
	{Name: "ZST2B", Summary: "Store 2 scalable vector registers, .B list",
		Word: 0xe4206000, Form: ExtFormSveStore, SveMode: ExtMemPair, SveShift: 0, Arr: ExtArrB, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: ZST2B (multiple structures); inst_gen.go + arm64sveenc.s"},
	{Name: "ZST2D", Summary: "Store 2 scalable vector registers, .D list",
		Word: 0xe5a06000, Form: ExtFormSveStore, SveMode: ExtMemPair, SveShift: 3, Arr: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: ZST2D (multiple structures); inst_gen.go + arm64sveenc.s"},
	{Name: "ZST2H", Summary: "Store 2 scalable vector registers, .H list",
		Word: 0xe4a06000, Form: ExtFormSveStore, SveMode: ExtMemPair, SveShift: 1, Arr: ExtArrH, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: ZST2H (multiple structures); inst_gen.go + arm64sveenc.s"},
	{Name: "ZST2Q", Summary: "Store 2 scalable vector registers, .Q list",
		Word: 0xe4600000, Form: ExtFormSveStore, SveMode: ExtMemPair, SveShift: 4, Arr: ExtArrQ, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: ST2Q (scalar plus register, scaled) as ZST2Q; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p1_SME2p1_INSN st2q"},
	{Name: "ZST2W", Summary: "Store 2 scalable vector registers, .W list",
		Word: 0xe5206000, Form: ExtFormSveStore, SveMode: ExtMemPair, SveShift: 2, Arr: ExtArrS, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: ZST2W (multiple structures); inst_gen.go + arm64sveenc.s"},
	{Name: "ZST3B", Summary: "Store 3 scalable vector registers, .B list",
		Word: 0xe4406000, Form: ExtFormSveStore, SveMode: ExtMemPair, SveShift: 0, Arr: ExtArrB, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: ZST3B (multiple structures); inst_gen.go + arm64sveenc.s"},
	{Name: "ZST3D", Summary: "Store 3 scalable vector registers, .D list",
		Word: 0xe5c06000, Form: ExtFormSveStore, SveMode: ExtMemPair, SveShift: 3, Arr: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: ZST3D (multiple structures); inst_gen.go + arm64sveenc.s"},
	{Name: "ZST3H", Summary: "Store 3 scalable vector registers, .H list",
		Word: 0xe4c06000, Form: ExtFormSveStore, SveMode: ExtMemPair, SveShift: 1, Arr: ExtArrH, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: ZST3H (multiple structures); inst_gen.go + arm64sveenc.s"},
	{Name: "ZST3Q", Summary: "Store 3 scalable vector registers, .Q list",
		Word: 0xe4a00000, Form: ExtFormSveStore, SveMode: ExtMemPair, SveShift: 4, Arr: ExtArrQ, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: ST3Q (scalar plus register, scaled) as ZST3Q; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p1_SME2p1_INSN st3q"},
	{Name: "ZST3W", Summary: "Store 3 scalable vector registers, .W list",
		Word: 0xe5406000, Form: ExtFormSveStore, SveMode: ExtMemPair, SveShift: 2, Arr: ExtArrS, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: ZST3W (multiple structures); inst_gen.go + arm64sveenc.s"},
	{Name: "ZST4B", Summary: "Store 4 scalable vector registers, .B list",
		Word: 0xe4606000, Form: ExtFormSveStore, SveMode: ExtMemPair, SveShift: 0, Arr: ExtArrB, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: ZST4B (multiple structures); inst_gen.go + arm64sveenc.s"},
	{Name: "ZST4D", Summary: "Store 4 scalable vector registers, .D list",
		Word: 0xe5e06000, Form: ExtFormSveStore, SveMode: ExtMemPair, SveShift: 3, Arr: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: ZST4D (multiple structures); inst_gen.go + arm64sveenc.s"},
	{Name: "ZST4H", Summary: "Store 4 scalable vector registers, .H list",
		Word: 0xe4e06000, Form: ExtFormSveStore, SveMode: ExtMemPair, SveShift: 1, Arr: ExtArrH, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: ZST4H (multiple structures); inst_gen.go + arm64sveenc.s"},
	{Name: "ZST4Q", Summary: "Store 4 scalable vector registers, .Q list",
		Word: 0xe4e00000, Form: ExtFormSveStore, SveMode: ExtMemPair, SveShift: 4, Arr: ExtArrQ, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: ST4Q (scalar plus register, scaled) as ZST4Q; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p1_SME2p1_INSN st4q"},
	{Name: "ZST4W", Summary: "Store 4 scalable vector registers, .W list",
		Word: 0xe5606000, Form: ExtFormSveStore, SveMode: ExtMemPair, SveShift: 2, Arr: ExtArrS, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: ZST4W (multiple structures); inst_gen.go + arm64sveenc.s"},

	// --- the SVE2 crypto family ----------------------------------------------
	//
	// The multi-precision carry steps (ADCLB, ADCLT, SBCLB, SBCLT), the SHA3
	// rotate (RAX1), the SM4 round and key (SM4E, SM4EKEY) and the AES round
	// and mix columns (AESD, AESE, AESIMC, AESMC).  Every arrangement is
	// locked into the word: .D for the carry steps and RAX1, .S for SM4, .B
	// for AES.  Provenance as above: the toolchain encoding table and its
	// generated corpus, both produced from Arm's official ISA description,
	// and the golden test pins every corpus line of the family.
	{Name: "ZADCLB", Summary: "Add vectors with carry, borrowing from a scalar, low half",
		Word: 0x4540d000, Form: ExtFormVectorsZm, Arr: ExtArrD, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: ADCLB; inst_gen.go + arm64sveenc.s"},
	{Name: "ZADCLT", Summary: "Add vectors with carry, borrowing from a scalar, top half",
		Word: 0x4540d400, Form: ExtFormVectorsZm, Arr: ExtArrD, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: ADCLT; inst_gen.go + arm64sveenc.s"},
	{Name: "ZSBCLB", Summary: "Subtract vectors with borrow, propagating a scalar, low half",
		Word: 0x45c0d000, Form: ExtFormVectorsZm, Arr: ExtArrD, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: SBCLOB/SBCLB; inst_gen.go + arm64sveenc.s"},
	{Name: "ZSBCLT", Summary: "Subtract vectors with borrow, propagating a scalar, top half",
		Word: 0x45c0d400, Form: ExtFormVectorsZm, Arr: ExtArrD, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: SBCLOT/SBCLT; inst_gen.go + arm64sveenc.s"},
	{Name: "ZRAX1", Summary: "SHA3 rotate and exclusive-or one quadword",
		Word: 0x4520f400, Form: ExtFormVectorsZm, Arr: ExtArrD, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: RAX1; inst_gen.go + arm64sveenc.s"},
	{Name: "ZSM4EKEY", Summary: "SM4 key expansion round over vector elements",
		Word: 0x4520f000, Form: ExtFormVectorsZm, Arr: ExtArrS, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: SM4EKEY; inst_gen.go + arm64sveenc.s"},
	{Name: "ZSM4E", Summary: "SM4 encryption round over vector elements",
		Word: 0x4523e000, Form: ExtFormZReadBack, Arr: ExtArrS, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: SM4E; inst_gen.go + arm64sveenc.s"},
	{Name: "ZAESD", Summary: "AES decryption round over vector elements",
		Word: 0x4522e400, Form: ExtFormZReadBack, Arr: ExtArrB, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: AESD; inst_gen.go + arm64sveenc.s"},
	{Name: "ZAESE", Summary: "AES encryption round over vector elements",
		Word: 0x4522e000, Form: ExtFormZReadBack, Arr: ExtArrB, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: AESE; inst_gen.go + arm64sveenc.s"},
	{Name: "ZAESIMC", Summary: "AES inverse mix columns over vector elements",
		Word: 0x4520e400, Form: ExtFormZSameReg, Arr: ExtArrB, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: AESIMC; inst_gen.go + arm64sveenc.s"},
	{Name: "ZAESMC", Summary: "AES mix columns over vector elements",
		Word: 0x4520e000, Form: ExtFormZSameReg, Arr: ExtArrB, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: AESMC; inst_gen.go + arm64sveenc.s"},

	// --- the SVE predicate counters and loop terminators -----------------------
	//
	// The count of active elements into a scalar (CNTP, PFIRSTP, PLASTP), the
	// predicate-counter steps whose scalar result the class drops (DECP, INCP
	// and the saturating variants) or writes back (the W spellings), and the
	// while-terminators CTERMEQ and CTERMNE that close SVE2 while-loops.  The
	// 32-bit while compares carry a W suffix and one bit of their own; the
	// pattern-immediate forms of CNTP and WHILE (SVE2.1) are not yet in the
	// layer.  Provenance as above, pinned by the golden test.
	{Name: "CTERMEQ", Summary: "Terminate a while-loop when the counters are equal",
		Word: 0x25e02000, Form: ExtFormCTerm, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: CTERMEQ (predicated); binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN ctermeq"},
	{Name: "CTERMEQW", Summary: "Terminate a while-loop when the 32-bit counters are equal",
		Word: 0x25a02000, Form: ExtFormCTerm, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: CTERMEQ (predicated) as CTERMEQW; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN ctermeq"},
	{Name: "CTERMNE", Summary: "Terminate a while-loop when the counters differ",
		Word: 0x25e02010, Form: ExtFormCTerm, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: CTERMNE (predicated); binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN ctermne"},
	{Name: "CTERMNEW", Summary: "Terminate a while-loop when the 32-bit counters differ",
		Word: 0x25a02010, Form: ExtFormCTerm, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: CTERMNE (predicated) as CTERMNEW; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN ctermne"},
	{Name: "PCNTP", Summary: "Count the active elements of a predicate into a register",
		Word: 0x25208000, Form: ExtFormCountP, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: CNTP as PCNTP; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN cntp"},
	{Name: "PFIRSTP", Summary: "Write one when the first element of a predicate is active",
		Word: 0x25218000, Form: ExtFormCountP, Size: extSizeBHSD, Feature: ExtFeatureSVE2p2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FIRSTP (the SVE2.2 counted form); binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p2_SME2p2_INSN firstp"},
	{Name: "PLASTP", Summary: "Write one when the last element of a predicate is active",
		Word: 0x25228000, Form: ExtFormCountP, Size: extSizeBHSD, Feature: ExtFeatureSVE2p2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: LASTP (the SVE2.2 counted form); binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p2_SME2p2_INSN lastp"},
	{Name: "PDECP", Summary: "Decrement a predicate counter by its active elements",
		Word: 0x252d8800, Form: ExtFormCountPn, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: DECP (predicate) as PDECP; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN decp"},
	{Name: "PINCP", Summary: "Increment a predicate counter by its active elements",
		Word: 0x252c8800, Form: ExtFormCountPn, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: INCP (predicate) as PINCP; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN incp"},
	{Name: "PSQDECP", Summary: "Decrement a predicate counter, saturating signed",
		Word: 0x252a8c00, Form: ExtFormCountPn, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: SQDECP (predicate) as PSQDECP; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN sqdecp"},
	{Name: "PSQINCP", Summary: "Increment a predicate counter, saturating signed",
		Word: 0x25288c00, Form: ExtFormCountPn, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: SQINCP (predicate) as PSQINCP; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN sqincp"},
	{Name: "PUQDECP", Summary: "Decrement a predicate counter, saturating unsigned",
		Word: 0x252b8c00, Form: ExtFormCountPn, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: UQDECP (predicate) as PUQDECP; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN uqdecp"},
	{Name: "PUQINCP", Summary: "Increment a predicate counter, saturating unsigned",
		Word: 0x25298c00, Form: ExtFormCountPn, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: UQINCP (predicate) as PUQINCP; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN uqincp"},
	{Name: "PUQDECPW", Summary: "Decrement a predicate counter, saturating unsigned, 32-bit",
		Word: 0x252b8800, Form: ExtFormCountPn, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: UQDECP (predicate, 32-bit) as PUQDECPW; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN uqdecp"},
	{Name: "PUQINCPW", Summary: "Increment a predicate counter, saturating unsigned, 32-bit",
		Word: 0x25298800, Form: ExtFormCountPn, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: UQINCP (predicate, 32-bit) as PUQINCPW; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN uqincp"},
	{Name: "PSQDECPW", Summary: "Decrement a register by a predicate's active elements, saturating signed",
		Word: 0x252a8800, Form: ExtFormCountPnW, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: SQDECP (scalar, 32-bit) as PSQDECPW; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN sqdecp"},
	{Name: "PSQINCPW", Summary: "Increment a register by a predicate's active elements, saturating signed",
		Word: 0x25288800, Form: ExtFormCountPnW, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: SQINCP (scalar, 32-bit) as PSQINCPW; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN sqincp"},
	{Name: "PWHILEGEW", Summary: "Build a predicate while the signed 32-bit comparison holds",
		Word: 0x25200000, Form: ExtFormWhile, Size: extSizeBHSD, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: WHILEGE (vectors, 32-bit) as PWHILEGEW; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2_INSN whilege"},
	{Name: "PWHILEGTW", Summary: "Build a predicate while the signed 32-bit comparison holds",
		Word: 0x25200010, Form: ExtFormWhile, Size: extSizeBHSD, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: WHILEGT (vectors, 32-bit) as PWHILEGTW; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2_INSN whilegt"},
	{Name: "PWHILEHIW", Summary: "Build a predicate while the unsigned 32-bit comparison holds",
		Word: 0x25200810, Form: ExtFormWhile, Size: extSizeBHSD, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: WHILEHI (vectors, 32-bit) as PWHILEHIW; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2_INSN whilehi"},
	{Name: "PWHILEHSW", Summary: "Build a predicate while the unsigned 32-bit comparison holds",
		Word: 0x25200800, Form: ExtFormWhile, Size: extSizeBHSD, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: WHILEHS (vectors, 32-bit) as PWHILEHSW; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2_INSN whilehs"},
	{Name: "PWHILELEW", Summary: "Build a predicate while the signed 32-bit comparison holds",
		Word: 0x25200410, Form: ExtFormWhile, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: WHILELE (32-bit) as PWHILELEW; inst_gen.go + arm64sveenc.s"},
	{Name: "PWHILELOW", Summary: "Build a predicate while the unsigned 32-bit comparison holds",
		Word: 0x25200c00, Form: ExtFormWhile, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: WHILELO (32-bit) as PWHILELOW; inst_gen.go + arm64sveenc.s"},
	{Name: "PWHILELSW", Summary: "Build a predicate while the unsigned 32-bit comparison holds",
		Word: 0x25200c10, Form: ExtFormWhile, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: WHILELS (32-bit) as PWHILELSW; inst_gen.go + arm64sveenc.s"},
	{Name: "PWHILELTW", Summary: "Build a predicate while the signed 32-bit comparison holds",
		Word: 0x25200400, Form: ExtFormWhile, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: WHILELT (32-bit) as PWHILELTW; inst_gen.go + arm64sveenc.s"},

	// --- the SVE reductions ----------------------------------------------------
	//
	// The integer, bitwise and floating-point reductions into the low lanes
	// of a SIMD register: ANDV, EORV and ORV (SVE2), SADDV and UADDV with
	// their D-sized accumulator, the maxima and minima, and the FP sums,
	// maxima and minima including FADDA's strict accumulation.  The size is
	// baked into the mnemonic and the word for every family but SADDV and
	// UADDV, where the source's arrangement carries it.
	{Name: "ZSADDVD", Summary: "Signed sum of the active elements into a SIMD register",
		Word: 0x04002000, Form: ExtFormReduce, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: SADDV as ZSADDVD; inst_gen.go + arm64sveenc.s"},
	{Name: "ZUADDVD", Summary: "Unsigned sum of the active elements into a SIMD register",
		Word: 0x04012000, Form: ExtFormReduce, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: UADDV as ZUADDVD; inst_gen.go + arm64sveenc.s"},
	{Name: "ZANDVB", Summary: "Bitwise and of the active elements",
		Word: 0x041a2000, Form: ExtFormReduce, Arr: ExtArrB, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: ANDV (horizontal reduction) as ZANDVB; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN andv"},
	{Name: "ZANDVH", Summary: "Bitwise and of the active elements",
		Word: 0x045a2000, Form: ExtFormReduce, Arr: ExtArrH, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: ANDV (horizontal reduction) as ZANDVH; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN andv"},
	{Name: "ZANDVS", Summary: "Bitwise and of the active elements",
		Word: 0x049a2000, Form: ExtFormReduce, Arr: ExtArrS, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: ANDV (horizontal reduction) as ZANDVS; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN andv"},
	{Name: "ZANDVD", Summary: "Bitwise and of the active elements",
		Word: 0x04da2000, Form: ExtFormReduce, Arr: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: ANDV (horizontal reduction) as ZANDVD; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN andv"},
	{Name: "ZEORVB", Summary: "Bitwise exclusive-or of the active elements",
		Word: 0x04192000, Form: ExtFormReduce, Arr: ExtArrB, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: EORV (horizontal reduction) as ZEORVB; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN eorv"},
	{Name: "ZEORVH", Summary: "Bitwise exclusive-or of the active elements",
		Word: 0x04592000, Form: ExtFormReduce, Arr: ExtArrH, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: EORV (horizontal reduction) as ZEORVH; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN eorv"},
	{Name: "ZEORVS", Summary: "Bitwise exclusive-or of the active elements",
		Word: 0x04992000, Form: ExtFormReduce, Arr: ExtArrS, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: EORV (horizontal reduction) as ZEORVS; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN eorv"},
	{Name: "ZEORVD", Summary: "Bitwise exclusive-or of the active elements",
		Word: 0x04d92000, Form: ExtFormReduce, Arr: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: EORV (horizontal reduction) as ZEORVD; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN eorv"},
	{Name: "ZORVB", Summary: "Bitwise or of the active elements",
		Word: 0x04182000, Form: ExtFormReduce, Arr: ExtArrB, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: ORV (horizontal reduction) as ZORVB; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN orv"},
	{Name: "ZORVH", Summary: "Bitwise or of the active elements",
		Word: 0x04582000, Form: ExtFormReduce, Arr: ExtArrH, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: ORV (horizontal reduction) as ZORVH; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN orv"},
	{Name: "ZORVS", Summary: "Bitwise or of the active elements",
		Word: 0x04982000, Form: ExtFormReduce, Arr: ExtArrS, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: ORV (horizontal reduction) as ZORVS; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN orv"},
	{Name: "ZORVD", Summary: "Bitwise or of the active elements",
		Word: 0x04d82000, Form: ExtFormReduce, Arr: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: ORV (horizontal reduction) as ZORVD; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN orv"},
	{Name: "ZSMAXVB", Summary: "Signed maximum of the active byte elements",
		Word: 0x04082000, Form: ExtFormReduce, Arr: ExtArrB, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: SMAXV as ZSMAXVB; inst_gen.go + arm64sveenc.s"},
	{Name: "ZSMAXVH", Summary: "Signed maximum of the active halfword elements",
		Word: 0x04482000, Form: ExtFormReduce, Arr: ExtArrH, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: SMAXV as ZSMAXVH; inst_gen.go + arm64sveenc.s"},
	{Name: "ZSMAXVS", Summary: "Signed maximum of the active word elements",
		Word: 0x04882000, Form: ExtFormReduce, Arr: ExtArrS, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: SMAXV as ZSMAXVS; inst_gen.go + arm64sveenc.s"},
	{Name: "ZSMAXVD", Summary: "Signed maximum of the active doubleword elements",
		Word: 0x04c82000, Form: ExtFormReduce, Arr: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: SMAXV as ZSMAXVD; inst_gen.go + arm64sveenc.s"},
	{Name: "ZSMINVB", Summary: "Signed minimum of the active byte elements",
		Word: 0x040a2000, Form: ExtFormReduce, Arr: ExtArrB, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: SMINV as ZSMINVB; inst_gen.go + arm64sveenc.s"},
	{Name: "ZSMINVH", Summary: "Signed minimum of the active halfword elements",
		Word: 0x044a2000, Form: ExtFormReduce, Arr: ExtArrH, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: SMINV as ZSMINVH; inst_gen.go + arm64sveenc.s"},
	{Name: "ZSMINVS", Summary: "Signed minimum of the active word elements",
		Word: 0x048a2000, Form: ExtFormReduce, Arr: ExtArrS, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: SMINV as ZSMINVS; inst_gen.go + arm64sveenc.s"},
	{Name: "ZSMINVD", Summary: "Signed minimum of the active doubleword elements",
		Word: 0x04ca2000, Form: ExtFormReduce, Arr: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: SMINV as ZSMINVD; inst_gen.go + arm64sveenc.s"},
	{Name: "ZUMAXVB", Summary: "Unsigned maximum of the active byte elements",
		Word: 0x04092000, Form: ExtFormReduce, Arr: ExtArrB, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: UMAXV as ZUMAXVB; inst_gen.go + arm64sveenc.s"},
	{Name: "ZUMAXVH", Summary: "Unsigned maximum of the active halfword elements",
		Word: 0x04492000, Form: ExtFormReduce, Arr: ExtArrH, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: UMAXV as ZUMAXVH; inst_gen.go + arm64sveenc.s"},
	{Name: "ZUMAXVS", Summary: "Unsigned maximum of the active word elements",
		Word: 0x04892000, Form: ExtFormReduce, Arr: ExtArrS, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: UMAXV as ZUMAXVS; inst_gen.go + arm64sveenc.s"},
	{Name: "ZUMAXVD", Summary: "Unsigned maximum of the active doubleword elements",
		Word: 0x04c92000, Form: ExtFormReduce, Arr: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: UMAXV as ZUMAXVD; inst_gen.go + arm64sveenc.s"},
	{Name: "ZUMINVB", Summary: "Unsigned minimum of the active byte elements",
		Word: 0x040b2000, Form: ExtFormReduce, Arr: ExtArrB, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: UMINV as ZUMINVB; inst_gen.go + arm64sveenc.s"},
	{Name: "ZUMINVH", Summary: "Unsigned minimum of the active halfword elements",
		Word: 0x044b2000, Form: ExtFormReduce, Arr: ExtArrH, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: UMINV as ZUMINVH; inst_gen.go + arm64sveenc.s"},
	{Name: "ZUMINVS", Summary: "Unsigned minimum of the active word elements",
		Word: 0x048b2000, Form: ExtFormReduce, Arr: ExtArrS, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: UMINV as ZUMINVS; inst_gen.go + arm64sveenc.s"},
	{Name: "ZUMINVD", Summary: "Unsigned minimum of the active doubleword elements",
		Word: 0x04cb2000, Form: ExtFormReduce, Arr: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: UMINV as ZUMINVD; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFADDVH", Summary: "Floating-point sum of the active halfword elements",
		Word: 0x65402000, Form: ExtFormReduce, Arr: ExtArrH, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FADDV as ZFADDVH; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFADDVS", Summary: "Floating-point sum of the active word elements",
		Word: 0x65802000, Form: ExtFormReduce, Arr: ExtArrS, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FADDV as ZFADDVS; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFADDVD", Summary: "Floating-point sum of the active doubleword elements",
		Word: 0x65c02000, Form: ExtFormReduce, Arr: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FADDV as ZFADDVD; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFMAXNMVH", Summary: "Floating-point maximum of the active halfword elements, quiet NaN",
		Word: 0x65442000, Form: ExtFormReduce, Arr: ExtArrH, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FMAXNMV as ZFMAXNMVH; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFMAXNMVS", Summary: "Floating-point maximum of the active word elements, quiet NaN",
		Word: 0x65842000, Form: ExtFormReduce, Arr: ExtArrS, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FMAXNMV as ZFMAXNMVS; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFMAXNMVD", Summary: "Floating-point maximum of the active doubleword elements, quiet NaN",
		Word: 0x65c42000, Form: ExtFormReduce, Arr: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FMAXNMV as ZFMAXNMVD; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFMAXVH", Summary: "Floating-point maximum of the active halfword elements",
		Word: 0x65462000, Form: ExtFormReduce, Arr: ExtArrH, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FMAXV as ZFMAXVH; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFMAXVS", Summary: "Floating-point maximum of the active word elements",
		Word: 0x65862000, Form: ExtFormReduce, Arr: ExtArrS, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FMAXV as ZFMAXVS; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFMAXVD", Summary: "Floating-point maximum of the active doubleword elements",
		Word: 0x65c62000, Form: ExtFormReduce, Arr: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FMAXV as ZFMAXVD; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFMINNMVH", Summary: "Floating-point minimum of the active halfword elements, quiet NaN",
		Word: 0x65452000, Form: ExtFormReduce, Arr: ExtArrH, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FMINNMV as ZFMINNMVH; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFMINNMVS", Summary: "Floating-point minimum of the active word elements, quiet NaN",
		Word: 0x65852000, Form: ExtFormReduce, Arr: ExtArrS, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FMINNMV as ZFMINNMVS; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFMINNMVD", Summary: "Floating-point minimum of the active doubleword elements, quiet NaN",
		Word: 0x65c52000, Form: ExtFormReduce, Arr: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FMINNMV as ZFMINNMVD; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFMINVH", Summary: "Floating-point minimum of the active halfword elements",
		Word: 0x65472000, Form: ExtFormReduce, Arr: ExtArrH, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FMINV as ZFMINVH; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFMINVS", Summary: "Floating-point minimum of the active word elements",
		Word: 0x65872000, Form: ExtFormReduce, Arr: ExtArrS, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FMINV as ZFMINVS; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFMINVD", Summary: "Floating-point minimum of the active doubleword elements",
		Word: 0x65c72000, Form: ExtFormReduce, Arr: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FMINV as ZFMINVD; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFADDAH", Summary: "Strict floating-point accumulation of the active halfword elements",
		Word: 0x65582000, Form: ExtFormReduceReadBack, Arr: ExtArrH, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FADDA as ZFADDAH; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFADDAS", Summary: "Strict floating-point accumulation of the active word elements",
		Word: 0x65982000, Form: ExtFormReduceReadBack, Arr: ExtArrS, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FADDA as ZFADDAS; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFADDAD", Summary: "Strict floating-point accumulation of the active doubleword elements",
		Word: 0x65d82000, Form: ExtFormReduceReadBack, Arr: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FADDA as ZFADDAD; inst_gen.go + arm64sveenc.s"},

	// --- the SVE gather loads and scatter stores --------------------------------
	//
	// The core addressing modes of the gather/scatter family over the plain,
	// sign-extended and first-fault loads and the stores: the two-general-
	// register pair (Rn{<<s})(Rm), the vector base with a general offset
	// (Zn.T{<<s})(Rm), the extended 32-bit offsets (Zn.S.UXTW{<<s})(Rm), the
	// immediate offset imm(Zn.T) whose displacement the encoder scales by the
	// access size into imm5, and the lone vector base (Zn.T) of the stores.
	// Every row is one corpus line with its operand fields masked out; the
	// list arrangement is part of the gather's identity (the offset index
	// size) and rides Arr locked.  The multi-register lists, the
	// non-temporal and replicate forms, the prefetches, the VL-scaled
	// offsets and the predicate-destination forms stay outside this stage.
	{Name: "ZLD1B", Summary: "Gather-load bytes to the active lanes",
		Word: 0xa4004000, Form: ExtFormSveLoad, Arr: ExtArrB, Feature: ExtFeatureSVE,
		SveMode: ExtMemPair, SveShift: 0, SveBase: ExtArrNone,
		Ref: "ARM DDI 0487J: gather/scatter (two general registers); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD1B", Summary: "Gather-load bytes to the active lanes",
		Word: 0xa4204000, Form: ExtFormSveLoad, Arr: ExtArrH, Feature: ExtFeatureSVE,
		SveMode: ExtMemPair, SveShift: 0, SveBase: ExtArrNone,
		Ref: "ARM DDI 0487J: gather/scatter (two general registers); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD1B", Summary: "Gather-load bytes to the active lanes",
		Word: 0xa4404000, Form: ExtFormSveLoad, Arr: ExtArrS, Feature: ExtFeatureSVE,
		SveMode: ExtMemPair, SveShift: 0, SveBase: ExtArrNone,
		Ref: "ARM DDI 0487J: gather/scatter (two general registers); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD1B", Summary: "Gather-load bytes to the active lanes",
		Word: 0xa4604000, Form: ExtFormSveLoad, Arr: ExtArrD, Feature: ExtFeatureSVE,
		SveMode: ExtMemPair, SveShift: 0, SveBase: ExtArrNone,
		Ref: "ARM DDI 0487J: gather/scatter (two general registers); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD1B", Summary: "Gather-load bytes to the active lanes",
		Word: 0xc440c000, Form: ExtFormSveLoad, Arr: ExtArrD, Feature: ExtFeatureSVE,
		SveMode: ExtMemVecOff, SveShift: 0, SveBase: ExtArrD,
		Ref: "ARM DDI 0487J: gather/scatter (vector base); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD1B", Summary: "Gather-load bytes to the active lanes",
		Word: 0x84004000, Form: ExtFormSveLoad, Arr: ExtArrS, Feature: ExtFeatureSVE,
		SveMode: ExtMemExt32, SveShift: 0, SveBase: ExtArrS,
		Ref: "ARM DDI 0487J: gather/scatter (extended 32-bit offsets); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD1D", Summary: "Gather-load doublewords to the active lanes",
		Word: 0xa5e04000, Form: ExtFormSveLoad, Arr: ExtArrD, Feature: ExtFeatureSVE,
		SveMode: ExtMemPair, SveShift: 3, SveBase: ExtArrNone,
		Ref: "ARM DDI 0487J: gather/scatter (two general registers); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD1D", Summary: "Gather-load doublewords to the active lanes",
		Word: 0xa5808000, Form: ExtFormSveLoad, Arr: ExtArrQ, Feature: ExtFeatureSVE2p1,
		SveMode: ExtMemPair, SveShift: 3, SveBase: ExtArrNone,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: LD1D (scalar plus register, scaled) as ZLD1D; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p1_INSN ld1d"},
	{Name: "ZLD1D", Summary: "Gather-load doublewords to the active lanes",
		Word: 0xc5e0c000, Form: ExtFormSveLoad, Arr: ExtArrD, Feature: ExtFeatureSVE,
		SveMode: ExtMemVecOff, SveShift: 3, SveBase: ExtArrD,
		Ref: "ARM DDI 0487J: gather/scatter (vector base); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD1D", Summary: "Gather-load doublewords to the active lanes",
		Word: 0xc5c0c000, Form: ExtFormSveLoad, Arr: ExtArrD, Feature: ExtFeatureSVE,
		SveMode: ExtMemVecOff, SveShift: 0, SveBase: ExtArrD,
		Ref: "ARM DDI 0487J: gather/scatter (vector base); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD1H", Summary: "Gather-load halfwords to the active lanes",
		Word: 0xa4a04000, Form: ExtFormSveLoad, Arr: ExtArrH, Feature: ExtFeatureSVE,
		SveMode: ExtMemPair, SveShift: 1, SveBase: ExtArrNone,
		Ref: "ARM DDI 0487J: gather/scatter (two general registers); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD1H", Summary: "Gather-load halfwords to the active lanes",
		Word: 0xa4c04000, Form: ExtFormSveLoad, Arr: ExtArrS, Feature: ExtFeatureSVE,
		SveMode: ExtMemPair, SveShift: 1, SveBase: ExtArrNone,
		Ref: "ARM DDI 0487J: gather/scatter (two general registers); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD1H", Summary: "Gather-load halfwords to the active lanes",
		Word: 0xa4e04000, Form: ExtFormSveLoad, Arr: ExtArrD, Feature: ExtFeatureSVE,
		SveMode: ExtMemPair, SveShift: 1, SveBase: ExtArrNone,
		Ref: "ARM DDI 0487J: gather/scatter (two general registers); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD1H", Summary: "Gather-load halfwords to the active lanes",
		Word: 0x84a04000, Form: ExtFormSveLoad, Arr: ExtArrS, Feature: ExtFeatureSVE,
		SveMode: ExtMemExt32, SveShift: 1, SveBase: ExtArrS,
		Ref: "ARM DDI 0487J: gather/scatter (extended 32-bit offsets); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD1H", Summary: "Gather-load halfwords to the active lanes",
		Word: 0xc4e0c000, Form: ExtFormSveLoad, Arr: ExtArrD, Feature: ExtFeatureSVE,
		SveMode: ExtMemVecOff, SveShift: 1, SveBase: ExtArrD,
		Ref: "ARM DDI 0487J: gather/scatter (vector base); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD1H", Summary: "Gather-load halfwords to the active lanes",
		Word: 0xc4c0c000, Form: ExtFormSveLoad, Arr: ExtArrD, Feature: ExtFeatureSVE,
		SveMode: ExtMemVecOff, SveShift: 0, SveBase: ExtArrD,
		Ref: "ARM DDI 0487J: gather/scatter (vector base); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD1H", Summary: "Gather-load halfwords to the active lanes",
		Word: 0x84804000, Form: ExtFormSveLoad, Arr: ExtArrS, Feature: ExtFeatureSVE,
		SveMode: ExtMemExt32, SveShift: 0, SveBase: ExtArrS,
		Ref: "ARM DDI 0487J: gather/scatter (extended 32-bit offsets); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD1Q", Summary: "Gather-load one 128-bit granule to the active lanes",
		Word: 0xc400a000, Form: ExtFormSveLoad, Arr: ExtArrQ, Feature: ExtFeatureSVE2p1,
		SveMode: ExtMemGenVecOff, SveShift: 0, SveBase: ExtArrD,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: LD1Q (vector plus scalar, extended offsets) as ZLD1Q; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p1_INSN ld1q"},
	{Name: "ZLD1SB", Summary: "Gather-load sign-extended bytes to the active lanes",
		Word: 0xa5c04000, Form: ExtFormSveLoad, Arr: ExtArrH, Feature: ExtFeatureSVE,
		SveMode: ExtMemPair, SveShift: 0, SveBase: ExtArrNone,
		Ref: "ARM DDI 0487J: gather/scatter (two general registers); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD1SB", Summary: "Gather-load sign-extended bytes to the active lanes",
		Word: 0xa5a04000, Form: ExtFormSveLoad, Arr: ExtArrS, Feature: ExtFeatureSVE,
		SveMode: ExtMemPair, SveShift: 0, SveBase: ExtArrNone,
		Ref: "ARM DDI 0487J: gather/scatter (two general registers); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD1SB", Summary: "Gather-load sign-extended bytes to the active lanes",
		Word: 0xa5804000, Form: ExtFormSveLoad, Arr: ExtArrD, Feature: ExtFeatureSVE,
		SveMode: ExtMemPair, SveShift: 0, SveBase: ExtArrNone,
		Ref: "ARM DDI 0487J: gather/scatter (two general registers); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD1SB", Summary: "Gather-load sign-extended bytes to the active lanes",
		Word: 0xc4408000, Form: ExtFormSveLoad, Arr: ExtArrD, Feature: ExtFeatureSVE,
		SveMode: ExtMemVecOff, SveShift: 0, SveBase: ExtArrD,
		Ref: "ARM DDI 0487J: gather/scatter (vector base); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD1SB", Summary: "Gather-load sign-extended bytes to the active lanes",
		Word: 0x84000000, Form: ExtFormSveLoad, Arr: ExtArrS, Feature: ExtFeatureSVE,
		SveMode: ExtMemExt32, SveShift: 0, SveBase: ExtArrS,
		Ref: "ARM DDI 0487J: gather/scatter (extended 32-bit offsets); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD1SH", Summary: "Gather-load sign-extended halfwords to the active lanes",
		Word: 0xa5204000, Form: ExtFormSveLoad, Arr: ExtArrS, Feature: ExtFeatureSVE,
		SveMode: ExtMemPair, SveShift: 1, SveBase: ExtArrNone,
		Ref: "ARM DDI 0487J: gather/scatter (two general registers); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD1SH", Summary: "Gather-load sign-extended halfwords to the active lanes",
		Word: 0xa5004000, Form: ExtFormSveLoad, Arr: ExtArrD, Feature: ExtFeatureSVE,
		SveMode: ExtMemPair, SveShift: 1, SveBase: ExtArrNone,
		Ref: "ARM DDI 0487J: gather/scatter (two general registers); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD1SH", Summary: "Gather-load sign-extended halfwords to the active lanes",
		Word: 0x84a00000, Form: ExtFormSveLoad, Arr: ExtArrS, Feature: ExtFeatureSVE,
		SveMode: ExtMemExt32, SveShift: 1, SveBase: ExtArrS,
		Ref: "ARM DDI 0487J: gather/scatter (extended 32-bit offsets); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD1SH", Summary: "Gather-load sign-extended halfwords to the active lanes",
		Word: 0xc4e08000, Form: ExtFormSveLoad, Arr: ExtArrD, Feature: ExtFeatureSVE,
		SveMode: ExtMemVecOff, SveShift: 1, SveBase: ExtArrD,
		Ref: "ARM DDI 0487J: gather/scatter (vector base); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD1SH", Summary: "Gather-load sign-extended halfwords to the active lanes",
		Word: 0xc4c08000, Form: ExtFormSveLoad, Arr: ExtArrD, Feature: ExtFeatureSVE,
		SveMode: ExtMemVecOff, SveShift: 0, SveBase: ExtArrD,
		Ref: "ARM DDI 0487J: gather/scatter (vector base); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD1SH", Summary: "Gather-load sign-extended halfwords to the active lanes",
		Word: 0x84800000, Form: ExtFormSveLoad, Arr: ExtArrS, Feature: ExtFeatureSVE,
		SveMode: ExtMemExt32, SveShift: 0, SveBase: ExtArrS,
		Ref: "ARM DDI 0487J: gather/scatter (extended 32-bit offsets); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD1SW", Summary: "Gather-load sign-extended words to the active lanes",
		Word: 0xa4804000, Form: ExtFormSveLoad, Arr: ExtArrD, Feature: ExtFeatureSVE,
		SveMode: ExtMemPair, SveShift: 2, SveBase: ExtArrNone,
		Ref: "ARM DDI 0487J: gather/scatter (two general registers); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD1SW", Summary: "Gather-load sign-extended words to the active lanes",
		Word: 0xc5608000, Form: ExtFormSveLoad, Arr: ExtArrD, Feature: ExtFeatureSVE,
		SveMode: ExtMemVecOff, SveShift: 2, SveBase: ExtArrD,
		Ref: "ARM DDI 0487J: gather/scatter (vector base); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD1SW", Summary: "Gather-load sign-extended words to the active lanes",
		Word: 0xc5408000, Form: ExtFormSveLoad, Arr: ExtArrD, Feature: ExtFeatureSVE,
		SveMode: ExtMemVecOff, SveShift: 0, SveBase: ExtArrD,
		Ref: "ARM DDI 0487J: gather/scatter (vector base); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD1W", Summary: "Gather-load words to the active lanes",
		Word: 0xa5404000, Form: ExtFormSveLoad, Arr: ExtArrS, Feature: ExtFeatureSVE,
		SveMode: ExtMemPair, SveShift: 2, SveBase: ExtArrNone,
		Ref: "ARM DDI 0487J: gather/scatter (two general registers); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD1W", Summary: "Gather-load words to the active lanes",
		Word: 0xa5604000, Form: ExtFormSveLoad, Arr: ExtArrD, Feature: ExtFeatureSVE,
		SveMode: ExtMemPair, SveShift: 2, SveBase: ExtArrNone,
		Ref: "ARM DDI 0487J: gather/scatter (two general registers); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD1W", Summary: "Gather-load words to the active lanes",
		Word: 0xa5008000, Form: ExtFormSveLoad, Arr: ExtArrQ, Feature: ExtFeatureSVE2p1,
		SveMode: ExtMemPair, SveShift: 2, SveBase: ExtArrNone,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: LD1W (scalar plus register, scaled) as ZLD1W; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p1_INSN ld1w"},
	{Name: "ZLD1W", Summary: "Gather-load words to the active lanes",
		Word: 0x85204000, Form: ExtFormSveLoad, Arr: ExtArrS, Feature: ExtFeatureSVE,
		SveMode: ExtMemExt32, SveShift: 2, SveBase: ExtArrS,
		Ref: "ARM DDI 0487J: gather/scatter (extended 32-bit offsets); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD1W", Summary: "Gather-load words to the active lanes",
		Word: 0xc560c000, Form: ExtFormSveLoad, Arr: ExtArrD, Feature: ExtFeatureSVE,
		SveMode: ExtMemVecOff, SveShift: 2, SveBase: ExtArrD,
		Ref: "ARM DDI 0487J: gather/scatter (vector base); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD1W", Summary: "Gather-load words to the active lanes",
		Word: 0xc540c000, Form: ExtFormSveLoad, Arr: ExtArrD, Feature: ExtFeatureSVE,
		SveMode: ExtMemVecOff, SveShift: 0, SveBase: ExtArrD,
		Ref: "ARM DDI 0487J: gather/scatter (vector base); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD1W", Summary: "Gather-load words to the active lanes",
		Word: 0x85004000, Form: ExtFormSveLoad, Arr: ExtArrS, Feature: ExtFeatureSVE,
		SveMode: ExtMemExt32, SveShift: 0, SveBase: ExtArrS,
		Ref: "ARM DDI 0487J: gather/scatter (extended 32-bit offsets); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLDFF1B", Summary: "First-fault gather-load bytes to the active lanes",
		Word: 0xa4006000, Form: ExtFormSveLoad, Arr: ExtArrB, Feature: ExtFeatureSVE,
		SveMode: ExtMemPair, SveShift: 0, SveBase: ExtArrNone,
		Ref: "ARM DDI 0487J: gather/scatter (two general registers); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLDFF1B", Summary: "First-fault gather-load bytes to the active lanes",
		Word: 0xa4206000, Form: ExtFormSveLoad, Arr: ExtArrH, Feature: ExtFeatureSVE,
		SveMode: ExtMemPair, SveShift: 0, SveBase: ExtArrNone,
		Ref: "ARM DDI 0487J: gather/scatter (two general registers); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLDFF1B", Summary: "First-fault gather-load bytes to the active lanes",
		Word: 0xa4406000, Form: ExtFormSveLoad, Arr: ExtArrS, Feature: ExtFeatureSVE,
		SveMode: ExtMemPair, SveShift: 0, SveBase: ExtArrNone,
		Ref: "ARM DDI 0487J: gather/scatter (two general registers); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLDFF1B", Summary: "First-fault gather-load bytes to the active lanes",
		Word: 0xa4606000, Form: ExtFormSveLoad, Arr: ExtArrD, Feature: ExtFeatureSVE,
		SveMode: ExtMemPair, SveShift: 0, SveBase: ExtArrNone,
		Ref: "ARM DDI 0487J: gather/scatter (two general registers); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLDFF1B", Summary: "First-fault gather-load bytes to the active lanes",
		Word: 0xc440e000, Form: ExtFormSveLoad, Arr: ExtArrD, Feature: ExtFeatureSVE,
		SveMode: ExtMemVecOff, SveShift: 0, SveBase: ExtArrD,
		Ref: "ARM DDI 0487J: gather/scatter (vector base); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLDFF1B", Summary: "First-fault gather-load bytes to the active lanes",
		Word: 0x84006000, Form: ExtFormSveLoad, Arr: ExtArrS, Feature: ExtFeatureSVE,
		SveMode: ExtMemExt32, SveShift: 0, SveBase: ExtArrS,
		Ref: "ARM DDI 0487J: gather/scatter (extended 32-bit offsets); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLDFF1D", Summary: "First-fault gather-load doublewords to the active lanes",
		Word: 0xa5e06000, Form: ExtFormSveLoad, Arr: ExtArrD, Feature: ExtFeatureSVE,
		SveMode: ExtMemPair, SveShift: 3, SveBase: ExtArrNone,
		Ref: "ARM DDI 0487J: gather/scatter (two general registers); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLDFF1D", Summary: "First-fault gather-load doublewords to the active lanes",
		Word: 0xc5e0e000, Form: ExtFormSveLoad, Arr: ExtArrD, Feature: ExtFeatureSVE,
		SveMode: ExtMemVecOff, SveShift: 3, SveBase: ExtArrD,
		Ref: "ARM DDI 0487J: gather/scatter (vector base); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLDFF1D", Summary: "First-fault gather-load doublewords to the active lanes",
		Word: 0xc5c0e000, Form: ExtFormSveLoad, Arr: ExtArrD, Feature: ExtFeatureSVE,
		SveMode: ExtMemVecOff, SveShift: 0, SveBase: ExtArrD,
		Ref: "ARM DDI 0487J: gather/scatter (vector base); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLDFF1H", Summary: "First-fault gather-load halfwords to the active lanes",
		Word: 0xa4a06000, Form: ExtFormSveLoad, Arr: ExtArrH, Feature: ExtFeatureSVE,
		SveMode: ExtMemPair, SveShift: 1, SveBase: ExtArrNone,
		Ref: "ARM DDI 0487J: gather/scatter (two general registers); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLDFF1H", Summary: "First-fault gather-load halfwords to the active lanes",
		Word: 0xa4c06000, Form: ExtFormSveLoad, Arr: ExtArrS, Feature: ExtFeatureSVE,
		SveMode: ExtMemPair, SveShift: 1, SveBase: ExtArrNone,
		Ref: "ARM DDI 0487J: gather/scatter (two general registers); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLDFF1H", Summary: "First-fault gather-load halfwords to the active lanes",
		Word: 0xa4e06000, Form: ExtFormSveLoad, Arr: ExtArrD, Feature: ExtFeatureSVE,
		SveMode: ExtMemPair, SveShift: 1, SveBase: ExtArrNone,
		Ref: "ARM DDI 0487J: gather/scatter (two general registers); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLDFF1H", Summary: "First-fault gather-load halfwords to the active lanes",
		Word: 0x84a06000, Form: ExtFormSveLoad, Arr: ExtArrS, Feature: ExtFeatureSVE,
		SveMode: ExtMemExt32, SveShift: 1, SveBase: ExtArrS,
		Ref: "ARM DDI 0487J: gather/scatter (extended 32-bit offsets); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLDFF1H", Summary: "First-fault gather-load halfwords to the active lanes",
		Word: 0xc4e0e000, Form: ExtFormSveLoad, Arr: ExtArrD, Feature: ExtFeatureSVE,
		SveMode: ExtMemVecOff, SveShift: 1, SveBase: ExtArrD,
		Ref: "ARM DDI 0487J: gather/scatter (vector base); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLDFF1H", Summary: "First-fault gather-load halfwords to the active lanes",
		Word: 0xc4c0e000, Form: ExtFormSveLoad, Arr: ExtArrD, Feature: ExtFeatureSVE,
		SveMode: ExtMemVecOff, SveShift: 0, SveBase: ExtArrD,
		Ref: "ARM DDI 0487J: gather/scatter (vector base); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLDFF1H", Summary: "First-fault gather-load halfwords to the active lanes",
		Word: 0x84806000, Form: ExtFormSveLoad, Arr: ExtArrS, Feature: ExtFeatureSVE,
		SveMode: ExtMemExt32, SveShift: 0, SveBase: ExtArrS,
		Ref: "ARM DDI 0487J: gather/scatter (extended 32-bit offsets); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLDFF1SB", Summary: "First-fault gather-load sign-extended bytes",
		Word: 0xa5c06000, Form: ExtFormSveLoad, Arr: ExtArrH, Feature: ExtFeatureSVE,
		SveMode: ExtMemPair, SveShift: 0, SveBase: ExtArrNone,
		Ref: "ARM DDI 0487J: gather/scatter (two general registers); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLDFF1SB", Summary: "First-fault gather-load sign-extended bytes",
		Word: 0xa5a06000, Form: ExtFormSveLoad, Arr: ExtArrS, Feature: ExtFeatureSVE,
		SveMode: ExtMemPair, SveShift: 0, SveBase: ExtArrNone,
		Ref: "ARM DDI 0487J: gather/scatter (two general registers); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLDFF1SB", Summary: "First-fault gather-load sign-extended bytes",
		Word: 0xa5806000, Form: ExtFormSveLoad, Arr: ExtArrD, Feature: ExtFeatureSVE,
		SveMode: ExtMemPair, SveShift: 0, SveBase: ExtArrNone,
		Ref: "ARM DDI 0487J: gather/scatter (two general registers); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLDFF1SB", Summary: "First-fault gather-load sign-extended bytes",
		Word: 0xc440a000, Form: ExtFormSveLoad, Arr: ExtArrD, Feature: ExtFeatureSVE,
		SveMode: ExtMemVecOff, SveShift: 0, SveBase: ExtArrD,
		Ref: "ARM DDI 0487J: gather/scatter (vector base); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLDFF1SB", Summary: "First-fault gather-load sign-extended bytes",
		Word: 0x84002000, Form: ExtFormSveLoad, Arr: ExtArrS, Feature: ExtFeatureSVE,
		SveMode: ExtMemExt32, SveShift: 0, SveBase: ExtArrS,
		Ref: "ARM DDI 0487J: gather/scatter (extended 32-bit offsets); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLDFF1SH", Summary: "First-fault gather-load sign-extended halfwords",
		Word: 0xa5206000, Form: ExtFormSveLoad, Arr: ExtArrS, Feature: ExtFeatureSVE,
		SveMode: ExtMemPair, SveShift: 1, SveBase: ExtArrNone,
		Ref: "ARM DDI 0487J: gather/scatter (two general registers); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLDFF1SH", Summary: "First-fault gather-load sign-extended halfwords",
		Word: 0xa5006000, Form: ExtFormSveLoad, Arr: ExtArrD, Feature: ExtFeatureSVE,
		SveMode: ExtMemPair, SveShift: 1, SveBase: ExtArrNone,
		Ref: "ARM DDI 0487J: gather/scatter (two general registers); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLDFF1SH", Summary: "First-fault gather-load sign-extended halfwords",
		Word: 0x84a02000, Form: ExtFormSveLoad, Arr: ExtArrS, Feature: ExtFeatureSVE,
		SveMode: ExtMemExt32, SveShift: 1, SveBase: ExtArrS,
		Ref: "ARM DDI 0487J: gather/scatter (extended 32-bit offsets); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLDFF1SH", Summary: "First-fault gather-load sign-extended halfwords",
		Word: 0xc4e0a000, Form: ExtFormSveLoad, Arr: ExtArrD, Feature: ExtFeatureSVE,
		SveMode: ExtMemVecOff, SveShift: 1, SveBase: ExtArrD,
		Ref: "ARM DDI 0487J: gather/scatter (vector base); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLDFF1SH", Summary: "First-fault gather-load sign-extended halfwords",
		Word: 0xc4c0a000, Form: ExtFormSveLoad, Arr: ExtArrD, Feature: ExtFeatureSVE,
		SveMode: ExtMemVecOff, SveShift: 0, SveBase: ExtArrD,
		Ref: "ARM DDI 0487J: gather/scatter (vector base); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLDFF1SH", Summary: "First-fault gather-load sign-extended halfwords",
		Word: 0x84802000, Form: ExtFormSveLoad, Arr: ExtArrS, Feature: ExtFeatureSVE,
		SveMode: ExtMemExt32, SveShift: 0, SveBase: ExtArrS,
		Ref: "ARM DDI 0487J: gather/scatter (extended 32-bit offsets); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLDFF1SW", Summary: "First-fault gather-load sign-extended words",
		Word: 0xa4806000, Form: ExtFormSveLoad, Arr: ExtArrD, Feature: ExtFeatureSVE,
		SveMode: ExtMemPair, SveShift: 2, SveBase: ExtArrNone,
		Ref: "ARM DDI 0487J: gather/scatter (two general registers); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLDFF1SW", Summary: "First-fault gather-load sign-extended words",
		Word: 0xc560a000, Form: ExtFormSveLoad, Arr: ExtArrD, Feature: ExtFeatureSVE,
		SveMode: ExtMemVecOff, SveShift: 2, SveBase: ExtArrD,
		Ref: "ARM DDI 0487J: gather/scatter (vector base); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLDFF1SW", Summary: "First-fault gather-load sign-extended words",
		Word: 0xc540a000, Form: ExtFormSveLoad, Arr: ExtArrD, Feature: ExtFeatureSVE,
		SveMode: ExtMemVecOff, SveShift: 0, SveBase: ExtArrD,
		Ref: "ARM DDI 0487J: gather/scatter (vector base); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLDFF1W", Summary: "First-fault gather-load words to the active lanes",
		Word: 0xa5406000, Form: ExtFormSveLoad, Arr: ExtArrS, Feature: ExtFeatureSVE,
		SveMode: ExtMemPair, SveShift: 2, SveBase: ExtArrNone,
		Ref: "ARM DDI 0487J: gather/scatter (two general registers); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLDFF1W", Summary: "First-fault gather-load words to the active lanes",
		Word: 0xa5606000, Form: ExtFormSveLoad, Arr: ExtArrD, Feature: ExtFeatureSVE,
		SveMode: ExtMemPair, SveShift: 2, SveBase: ExtArrNone,
		Ref: "ARM DDI 0487J: gather/scatter (two general registers); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLDFF1W", Summary: "First-fault gather-load words to the active lanes",
		Word: 0x85206000, Form: ExtFormSveLoad, Arr: ExtArrS, Feature: ExtFeatureSVE,
		SveMode: ExtMemExt32, SveShift: 2, SveBase: ExtArrS,
		Ref: "ARM DDI 0487J: gather/scatter (extended 32-bit offsets); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLDFF1W", Summary: "First-fault gather-load words to the active lanes",
		Word: 0xc560e000, Form: ExtFormSveLoad, Arr: ExtArrD, Feature: ExtFeatureSVE,
		SveMode: ExtMemVecOff, SveShift: 2, SveBase: ExtArrD,
		Ref: "ARM DDI 0487J: gather/scatter (vector base); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLDFF1W", Summary: "First-fault gather-load words to the active lanes",
		Word: 0xc540e000, Form: ExtFormSveLoad, Arr: ExtArrD, Feature: ExtFeatureSVE,
		SveMode: ExtMemVecOff, SveShift: 0, SveBase: ExtArrD,
		Ref: "ARM DDI 0487J: gather/scatter (vector base); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLDFF1W", Summary: "First-fault gather-load words to the active lanes",
		Word: 0x85006000, Form: ExtFormSveLoad, Arr: ExtArrS, Feature: ExtFeatureSVE,
		SveMode: ExtMemExt32, SveShift: 0, SveBase: ExtArrS,
		Ref: "ARM DDI 0487J: gather/scatter (extended 32-bit offsets); inst_gen.go + arm64sveenc.s"},
	{Name: "ZST1B", Summary: "Scatter-store bytes from the active lanes",
		Word: 0xe4604000, Form: ExtFormSveStore, Arr: ExtArrD, Feature: ExtFeatureSVE,
		SveMode: ExtMemPair, SveShift: 0, SveBase: ExtArrNone,
		Ref: "ARM DDI 0487J: gather/scatter (two general registers); inst_gen.go + arm64sveenc.s"},
	{Name: "ZST1B", Summary: "Scatter-store bytes from the active lanes",
		Word: 0xe4008000, Form: ExtFormSveStore, Arr: ExtArrD, Feature: ExtFeatureSVE,
		SveMode: ExtMemExt32, SveShift: 0, SveBase: ExtArrD,
		Ref: "ARM DDI 0487J: gather/scatter (extended 32-bit offsets); inst_gen.go + arm64sveenc.s"},
	{Name: "ZST1B", Summary: "Scatter-store bytes from the active lanes",
		Word: 0xe4408000, Form: ExtFormSveStore, Arr: ExtArrS, Feature: ExtFeatureSVE,
		SveMode: ExtMemExt32, SveShift: 0, SveBase: ExtArrS,
		Ref: "ARM DDI 0487J: gather/scatter (extended 32-bit offsets); inst_gen.go + arm64sveenc.s"},
	{Name: "ZST1B", Summary: "Scatter-store bytes from the active lanes",
		Word: 0xe400a000, Form: ExtFormSveStore, Arr: ExtArrD, Feature: ExtFeatureSVE,
		SveMode: ExtMemVecOff, SveShift: 0, SveBase: ExtArrD,
		Ref: "ARM DDI 0487J: gather/scatter (vector base); inst_gen.go + arm64sveenc.s"},
	{Name: "ZST1D", Summary: "Scatter-store doublewords from the active lanes",
		Word: 0xe5e04000, Form: ExtFormSveStore, Arr: ExtArrD, Feature: ExtFeatureSVE,
		SveMode: ExtMemPair, SveShift: 3, SveBase: ExtArrNone,
		Ref: "ARM DDI 0487J: gather/scatter (two general registers); inst_gen.go + arm64sveenc.s"},
	{Name: "ZST1D", Summary: "Scatter-store doublewords from the active lanes",
		Word: 0xe5c04000, Form: ExtFormSveStore, Arr: ExtArrQ, Feature: ExtFeatureSVE2p1,
		SveMode: ExtMemPair, SveShift: 3, SveBase: ExtArrNone,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: ST1D (scalar plus register, scaled) as ZST1D; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p1_INSN st1d"},
	{Name: "ZST1D", Summary: "Scatter-store doublewords from the active lanes",
		Word: 0xe5a08000, Form: ExtFormSveStore, Arr: ExtArrD, Feature: ExtFeatureSVE,
		SveMode: ExtMemExt32, SveShift: 3, SveBase: ExtArrD,
		Ref: "ARM DDI 0487J: gather/scatter (extended 32-bit offsets); inst_gen.go + arm64sveenc.s"},
	{Name: "ZST1D", Summary: "Scatter-store doublewords from the active lanes",
		Word: 0xe5808000, Form: ExtFormSveStore, Arr: ExtArrD, Feature: ExtFeatureSVE,
		SveMode: ExtMemExt32, SveShift: 0, SveBase: ExtArrD,
		Ref: "ARM DDI 0487J: gather/scatter (extended 32-bit offsets); inst_gen.go + arm64sveenc.s"},
	{Name: "ZST1D", Summary: "Scatter-store doublewords from the active lanes",
		Word: 0xe5a0a000, Form: ExtFormSveStore, Arr: ExtArrD, Feature: ExtFeatureSVE,
		SveMode: ExtMemVecOff, SveShift: 3, SveBase: ExtArrD,
		Ref: "ARM DDI 0487J: gather/scatter (vector base); inst_gen.go + arm64sveenc.s"},
	{Name: "ZST1D", Summary: "Scatter-store doublewords from the active lanes",
		Word: 0xe580a000, Form: ExtFormSveStore, Arr: ExtArrD, Feature: ExtFeatureSVE,
		SveMode: ExtMemVecOff, SveShift: 0, SveBase: ExtArrD,
		Ref: "ARM DDI 0487J: gather/scatter (vector base); inst_gen.go + arm64sveenc.s"},
	{Name: "ZST1H", Summary: "Scatter-store halfwords from the active lanes",
		Word: 0xe4e04000, Form: ExtFormSveStore, Arr: ExtArrD, Feature: ExtFeatureSVE,
		SveMode: ExtMemPair, SveShift: 1, SveBase: ExtArrNone,
		Ref: "ARM DDI 0487J: gather/scatter (two general registers); inst_gen.go + arm64sveenc.s"},
	{Name: "ZST1H", Summary: "Scatter-store halfwords from the active lanes",
		Word: 0xe4e08000, Form: ExtFormSveStore, Arr: ExtArrS, Feature: ExtFeatureSVE,
		SveMode: ExtMemExt32, SveShift: 1, SveBase: ExtArrS,
		Ref: "ARM DDI 0487J: gather/scatter (extended 32-bit offsets); inst_gen.go + arm64sveenc.s"},
	{Name: "ZST1H", Summary: "Scatter-store halfwords from the active lanes",
		Word: 0xe4a08000, Form: ExtFormSveStore, Arr: ExtArrD, Feature: ExtFeatureSVE,
		SveMode: ExtMemExt32, SveShift: 1, SveBase: ExtArrD,
		Ref: "ARM DDI 0487J: gather/scatter (extended 32-bit offsets); inst_gen.go + arm64sveenc.s"},
	{Name: "ZST1H", Summary: "Scatter-store halfwords from the active lanes",
		Word: 0xe4808000, Form: ExtFormSveStore, Arr: ExtArrD, Feature: ExtFeatureSVE,
		SveMode: ExtMemExt32, SveShift: 0, SveBase: ExtArrD,
		Ref: "ARM DDI 0487J: gather/scatter (extended 32-bit offsets); inst_gen.go + arm64sveenc.s"},
	{Name: "ZST1H", Summary: "Scatter-store halfwords from the active lanes",
		Word: 0xe4c08000, Form: ExtFormSveStore, Arr: ExtArrS, Feature: ExtFeatureSVE,
		SveMode: ExtMemExt32, SveShift: 0, SveBase: ExtArrS,
		Ref: "ARM DDI 0487J: gather/scatter (extended 32-bit offsets); inst_gen.go + arm64sveenc.s"},
	{Name: "ZST1H", Summary: "Scatter-store halfwords from the active lanes",
		Word: 0xe4a0a000, Form: ExtFormSveStore, Arr: ExtArrD, Feature: ExtFeatureSVE,
		SveMode: ExtMemVecOff, SveShift: 1, SveBase: ExtArrD,
		Ref: "ARM DDI 0487J: gather/scatter (vector base); inst_gen.go + arm64sveenc.s"},
	{Name: "ZST1H", Summary: "Scatter-store halfwords from the active lanes",
		Word: 0xe480a000, Form: ExtFormSveStore, Arr: ExtArrD, Feature: ExtFeatureSVE,
		SveMode: ExtMemVecOff, SveShift: 0, SveBase: ExtArrD,
		Ref: "ARM DDI 0487J: gather/scatter (vector base); inst_gen.go + arm64sveenc.s"},
	{Name: "ZST1Q", Summary: "Scatter-store one 128-bit granule from the active lanes",
		Word: 0xe4202000, Form: ExtFormSveStore, Arr: ExtArrQ, Feature: ExtFeatureSVE2p1,
		SveMode: ExtMemGenVecOff, SveShift: 0, SveBase: ExtArrD,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: ST1Q (vector plus scalar, extended offsets) as ZST1Q; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p1_INSN st1q"},
	{Name: "ZST1W", Summary: "Scatter-store words from the active lanes",
		Word: 0xe5604000, Form: ExtFormSveStore, Arr: ExtArrD, Feature: ExtFeatureSVE,
		SveMode: ExtMemPair, SveShift: 2, SveBase: ExtArrNone,
		Ref: "ARM DDI 0487J: gather/scatter (two general registers); inst_gen.go + arm64sveenc.s"},
	{Name: "ZST1W", Summary: "Scatter-store words from the active lanes",
		Word: 0xe5004000, Form: ExtFormSveStore, Arr: ExtArrQ, Feature: ExtFeatureSVE2p1,
		SveMode: ExtMemPair, SveShift: 2, SveBase: ExtArrNone,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: ST1W (scalar plus register, scaled) as ZST1W; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p1_INSN st1w"},
	{Name: "ZST1W", Summary: "Scatter-store words from the active lanes",
		Word: 0xe5608000, Form: ExtFormSveStore, Arr: ExtArrS, Feature: ExtFeatureSVE,
		SveMode: ExtMemExt32, SveShift: 2, SveBase: ExtArrS,
		Ref: "ARM DDI 0487J: gather/scatter (extended 32-bit offsets); inst_gen.go + arm64sveenc.s"},
	{Name: "ZST1W", Summary: "Scatter-store words from the active lanes",
		Word: 0xe5208000, Form: ExtFormSveStore, Arr: ExtArrD, Feature: ExtFeatureSVE,
		SveMode: ExtMemExt32, SveShift: 2, SveBase: ExtArrD,
		Ref: "ARM DDI 0487J: gather/scatter (extended 32-bit offsets); inst_gen.go + arm64sveenc.s"},
	{Name: "ZST1W", Summary: "Scatter-store words from the active lanes",
		Word: 0xe5008000, Form: ExtFormSveStore, Arr: ExtArrD, Feature: ExtFeatureSVE,
		SveMode: ExtMemExt32, SveShift: 0, SveBase: ExtArrD,
		Ref: "ARM DDI 0487J: gather/scatter (extended 32-bit offsets); inst_gen.go + arm64sveenc.s"},
	{Name: "ZST1W", Summary: "Scatter-store words from the active lanes",
		Word: 0xe5408000, Form: ExtFormSveStore, Arr: ExtArrS, Feature: ExtFeatureSVE,
		SveMode: ExtMemExt32, SveShift: 0, SveBase: ExtArrS,
		Ref: "ARM DDI 0487J: gather/scatter (extended 32-bit offsets); inst_gen.go + arm64sveenc.s"},
	{Name: "ZST1W", Summary: "Scatter-store words from the active lanes",
		Word: 0xe520a000, Form: ExtFormSveStore, Arr: ExtArrD, Feature: ExtFeatureSVE,
		SveMode: ExtMemVecOff, SveShift: 2, SveBase: ExtArrD,
		Ref: "ARM DDI 0487J: gather/scatter (vector base); inst_gen.go + arm64sveenc.s"},
	{Name: "ZST1W", Summary: "Scatter-store words from the active lanes",
		Word: 0xe500a000, Form: ExtFormSveStore, Arr: ExtArrD, Feature: ExtFeatureSVE,
		SveMode: ExtMemVecOff, SveShift: 0, SveBase: ExtArrD,
		Ref: "ARM DDI 0487J: gather/scatter (vector base); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD1B", Summary: "Gather-load bytes to the active lanes",
		Word: 0x8420c000, Form: ExtFormSveLoad, Arr: ExtArrS, Feature: ExtFeatureSVE,
		SveMode: ExtMemImm, SveShift: 0, SveBase: ExtArrS,
		Ref: "ARM DDI 0487J: gather/scatter (immediate offset); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD1B", Summary: "Gather-load bytes to the active lanes",
		Word: 0xc420c000, Form: ExtFormSveLoad, Arr: ExtArrD, Feature: ExtFeatureSVE,
		SveMode: ExtMemImm, SveShift: 0, SveBase: ExtArrD,
		Ref: "ARM DDI 0487J: gather/scatter (immediate offset); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD1D", Summary: "Gather-load doublewords to the active lanes",
		Word: 0xc5a0c000, Form: ExtFormSveLoad, Arr: ExtArrD, Feature: ExtFeatureSVE,
		SveMode: ExtMemImm, SveShift: 3, SveBase: ExtArrD,
		Ref: "ARM DDI 0487J: gather/scatter (immediate offset); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD1H", Summary: "Gather-load halfwords to the active lanes",
		Word: 0x84a0c000, Form: ExtFormSveLoad, Arr: ExtArrS, Feature: ExtFeatureSVE,
		SveMode: ExtMemImm, SveShift: 1, SveBase: ExtArrS,
		Ref: "ARM DDI 0487J: gather/scatter (immediate offset); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD1H", Summary: "Gather-load halfwords to the active lanes",
		Word: 0xc4a0c000, Form: ExtFormSveLoad, Arr: ExtArrD, Feature: ExtFeatureSVE,
		SveMode: ExtMemImm, SveShift: 1, SveBase: ExtArrD,
		Ref: "ARM DDI 0487J: gather/scatter (immediate offset); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD1SB", Summary: "Gather-load sign-extended bytes to the active lanes",
		Word: 0x84208000, Form: ExtFormSveLoad, Arr: ExtArrS, Feature: ExtFeatureSVE,
		SveMode: ExtMemImm, SveShift: 0, SveBase: ExtArrS,
		Ref: "ARM DDI 0487J: gather/scatter (immediate offset); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD1SB", Summary: "Gather-load sign-extended bytes to the active lanes",
		Word: 0xc4208000, Form: ExtFormSveLoad, Arr: ExtArrD, Feature: ExtFeatureSVE,
		SveMode: ExtMemImm, SveShift: 0, SveBase: ExtArrD,
		Ref: "ARM DDI 0487J: gather/scatter (immediate offset); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD1SH", Summary: "Gather-load sign-extended halfwords to the active lanes",
		Word: 0x84a08000, Form: ExtFormSveLoad, Arr: ExtArrS, Feature: ExtFeatureSVE,
		SveMode: ExtMemImm, SveShift: 1, SveBase: ExtArrS,
		Ref: "ARM DDI 0487J: gather/scatter (immediate offset); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD1SH", Summary: "Gather-load sign-extended halfwords to the active lanes",
		Word: 0xc4a08000, Form: ExtFormSveLoad, Arr: ExtArrD, Feature: ExtFeatureSVE,
		SveMode: ExtMemImm, SveShift: 1, SveBase: ExtArrD,
		Ref: "ARM DDI 0487J: gather/scatter (immediate offset); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD1SW", Summary: "Gather-load sign-extended words to the active lanes",
		Word: 0xc5208000, Form: ExtFormSveLoad, Arr: ExtArrD, Feature: ExtFeatureSVE,
		SveMode: ExtMemImm, SveShift: 2, SveBase: ExtArrD,
		Ref: "ARM DDI 0487J: gather/scatter (immediate offset); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD1W", Summary: "Gather-load words to the active lanes",
		Word: 0x8520c000, Form: ExtFormSveLoad, Arr: ExtArrS, Feature: ExtFeatureSVE,
		SveMode: ExtMemImm, SveShift: 2, SveBase: ExtArrS,
		Ref: "ARM DDI 0487J: gather/scatter (immediate offset); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD1W", Summary: "Gather-load words to the active lanes",
		Word: 0xc520c000, Form: ExtFormSveLoad, Arr: ExtArrD, Feature: ExtFeatureSVE,
		SveMode: ExtMemImm, SveShift: 2, SveBase: ExtArrD,
		Ref: "ARM DDI 0487J: gather/scatter (immediate offset); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLDFF1B", Summary: "First-fault gather-load bytes to the active lanes",
		Word: 0x8420e000, Form: ExtFormSveLoad, Arr: ExtArrS, Feature: ExtFeatureSVE,
		SveMode: ExtMemImm, SveShift: 0, SveBase: ExtArrS,
		Ref: "ARM DDI 0487J: gather/scatter (immediate offset); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLDFF1B", Summary: "First-fault gather-load bytes to the active lanes",
		Word: 0xc420e000, Form: ExtFormSveLoad, Arr: ExtArrD, Feature: ExtFeatureSVE,
		SveMode: ExtMemImm, SveShift: 0, SveBase: ExtArrD,
		Ref: "ARM DDI 0487J: gather/scatter (immediate offset); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLDFF1D", Summary: "First-fault gather-load doublewords to the active lanes",
		Word: 0xc5a0e000, Form: ExtFormSveLoad, Arr: ExtArrD, Feature: ExtFeatureSVE,
		SveMode: ExtMemImm, SveShift: 3, SveBase: ExtArrD,
		Ref: "ARM DDI 0487J: gather/scatter (immediate offset); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLDFF1H", Summary: "First-fault gather-load halfwords to the active lanes",
		Word: 0x84a0e000, Form: ExtFormSveLoad, Arr: ExtArrS, Feature: ExtFeatureSVE,
		SveMode: ExtMemImm, SveShift: 1, SveBase: ExtArrS,
		Ref: "ARM DDI 0487J: gather/scatter (immediate offset); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLDFF1H", Summary: "First-fault gather-load halfwords to the active lanes",
		Word: 0xc4a0e000, Form: ExtFormSveLoad, Arr: ExtArrD, Feature: ExtFeatureSVE,
		SveMode: ExtMemImm, SveShift: 1, SveBase: ExtArrD,
		Ref: "ARM DDI 0487J: gather/scatter (immediate offset); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLDFF1SB", Summary: "First-fault gather-load sign-extended bytes",
		Word: 0x8420a000, Form: ExtFormSveLoad, Arr: ExtArrS, Feature: ExtFeatureSVE,
		SveMode: ExtMemImm, SveShift: 0, SveBase: ExtArrS,
		Ref: "ARM DDI 0487J: gather/scatter (immediate offset); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLDFF1SB", Summary: "First-fault gather-load sign-extended bytes",
		Word: 0xc420a000, Form: ExtFormSveLoad, Arr: ExtArrD, Feature: ExtFeatureSVE,
		SveMode: ExtMemImm, SveShift: 0, SveBase: ExtArrD,
		Ref: "ARM DDI 0487J: gather/scatter (immediate offset); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLDFF1SH", Summary: "First-fault gather-load sign-extended halfwords",
		Word: 0x84a0a000, Form: ExtFormSveLoad, Arr: ExtArrS, Feature: ExtFeatureSVE,
		SveMode: ExtMemImm, SveShift: 1, SveBase: ExtArrS,
		Ref: "ARM DDI 0487J: gather/scatter (immediate offset); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLDFF1SH", Summary: "First-fault gather-load sign-extended halfwords",
		Word: 0xc4a0a000, Form: ExtFormSveLoad, Arr: ExtArrD, Feature: ExtFeatureSVE,
		SveMode: ExtMemImm, SveShift: 1, SveBase: ExtArrD,
		Ref: "ARM DDI 0487J: gather/scatter (immediate offset); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLDFF1SW", Summary: "First-fault gather-load sign-extended words",
		Word: 0xc520a000, Form: ExtFormSveLoad, Arr: ExtArrD, Feature: ExtFeatureSVE,
		SveMode: ExtMemImm, SveShift: 2, SveBase: ExtArrD,
		Ref: "ARM DDI 0487J: gather/scatter (immediate offset); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLDFF1W", Summary: "First-fault gather-load words to the active lanes",
		Word: 0x8520e000, Form: ExtFormSveLoad, Arr: ExtArrS, Feature: ExtFeatureSVE,
		SveMode: ExtMemImm, SveShift: 2, SveBase: ExtArrS,
		Ref: "ARM DDI 0487J: gather/scatter (immediate offset); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLDFF1W", Summary: "First-fault gather-load words to the active lanes",
		Word: 0xc520e000, Form: ExtFormSveLoad, Arr: ExtArrD, Feature: ExtFeatureSVE,
		SveMode: ExtMemImm, SveShift: 2, SveBase: ExtArrD,
		Ref: "ARM DDI 0487J: gather/scatter (immediate offset); inst_gen.go + arm64sveenc.s"},
	{Name: "ZST1B", Summary: "Scatter-store bytes from the active lanes",
		Word: 0xe460a000, Form: ExtFormSveStore, Arr: ExtArrS, Feature: ExtFeatureSVE,
		SveMode: ExtMemImm, SveShift: 0, SveBase: ExtArrS,
		Ref: "ARM DDI 0487J: gather/scatter (immediate offset); inst_gen.go + arm64sveenc.s"},
	{Name: "ZST1B", Summary: "Scatter-store bytes from the active lanes",
		Word: 0xe440a000, Form: ExtFormSveStore, Arr: ExtArrD, Feature: ExtFeatureSVE,
		SveMode: ExtMemImm, SveShift: 0, SveBase: ExtArrD,
		Ref: "ARM DDI 0487J: gather/scatter (immediate offset); inst_gen.go + arm64sveenc.s"},
	{Name: "ZST1D", Summary: "Scatter-store doublewords from the active lanes",
		Word: 0xe5c0a000, Form: ExtFormSveStore, Arr: ExtArrD, Feature: ExtFeatureSVE,
		SveMode: ExtMemVecBase, SveShift: 0, SveBase: ExtArrD,
		Ref: "ARM DDI 0487J: gather/scatter (vector base alone); inst_gen.go + arm64sveenc.s"},
	{Name: "ZST1H", Summary: "Scatter-store halfwords from the active lanes",
		Word: 0xe4e0a000, Form: ExtFormSveStore, Arr: ExtArrS, Feature: ExtFeatureSVE,
		SveMode: ExtMemImm, SveShift: 1, SveBase: ExtArrS,
		Ref: "ARM DDI 0487J: gather/scatter (immediate offset); inst_gen.go + arm64sveenc.s"},
	{Name: "ZST1H", Summary: "Scatter-store halfwords from the active lanes",
		Word: 0xe4c0a000, Form: ExtFormSveStore, Arr: ExtArrD, Feature: ExtFeatureSVE,
		SveMode: ExtMemImm, SveShift: 1, SveBase: ExtArrD,
		Ref: "ARM DDI 0487J: gather/scatter (immediate offset); inst_gen.go + arm64sveenc.s"},
	{Name: "ZST1W", Summary: "Scatter-store words from the active lanes",
		Word: 0xe560a000, Form: ExtFormSveStore, Arr: ExtArrS, Feature: ExtFeatureSVE,
		SveMode: ExtMemVecBase, SveShift: 0, SveBase: ExtArrS,
		Ref: "ARM DDI 0487J: gather/scatter (vector base alone); inst_gen.go + arm64sveenc.s"},
	{Name: "ZST1W", Summary: "Scatter-store words from the active lanes",
		Word: 0xe540a000, Form: ExtFormSveStore, Arr: ExtArrD, Feature: ExtFeatureSVE,
		SveMode: ExtMemVecBase, SveShift: 0, SveBase: ExtArrD,
		Ref: "ARM DDI 0487J: gather/scatter (vector base alone); inst_gen.go + arm64sveenc.s"},
	// The shift-immediate classes: the SVE2 narrowing and widening
	// three-vector shifts and the predicated saturating left shifts.  The
	// amount rides the class's tsz:imm3 fields, whose tsz bits double as
	// the arrangement spelling: right shifts take C = 2 x esize - amount
	// over the destination's element size, left shifts C = esize + amount
	// over the source's (or the destination's own, in the predicated
	// class), and C splits imm3, a two-bit tsz chunk and a one- or
	// two-bit tsz top.  Provenance as above: the toolchain encoding table
	// and its generated corpus, both produced from Arm's official ISA
	// description, and the golden test pins every corpus line of the
	// covered classes.
	{Name: "ZSQSHRUNB", Summary: "Shift right narrowing, unsigned results from signed, bottom",
		Word: 0x45200000, Form: ExtFormShiftImmNarrow, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: SQSHRUN (narrowing, immediate); inst_gen.go + arm64sveenc.s"},
	{Name: "ZSQSHRUNT", Summary: "Shift right narrowing, unsigned results from signed, top",
		Word: 0x45200400, Form: ExtFormShiftImmNarrow, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: SQSHRUN (narrowing, immediate); inst_gen.go + arm64sveenc.s"},
	{Name: "ZSHRNB", Summary: "Shift right narrowing by immediate, bottom",
		Word: 0x45201000, Form: ExtFormShiftImmNarrow, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: SHRN (narrowing, immediate); inst_gen.go + arm64sveenc.s"},
	{Name: "ZSHRNT", Summary: "Shift right narrowing by immediate, top",
		Word: 0x45201400, Form: ExtFormShiftImmNarrow, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: SHRN (narrowing, immediate); inst_gen.go + arm64sveenc.s"},
	{Name: "ZRSHRNB", Summary: "Rounding shift right narrowing by immediate, bottom",
		Word: 0x45201800, Form: ExtFormShiftImmNarrow, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: RSHRN (narrowing, immediate); inst_gen.go + arm64sveenc.s"},
	{Name: "ZRSHRNT", Summary: "Rounding shift right narrowing by immediate, top",
		Word: 0x45201c00, Form: ExtFormShiftImmNarrow, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: RSHRN (narrowing, immediate); inst_gen.go + arm64sveenc.s"},
	{Name: "ZSQSHRNB", Summary: "Saturating signed shift right narrowing by immediate, bottom",
		Word: 0x45202000, Form: ExtFormShiftImmNarrow, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: SQSHRN (narrowing, immediate); inst_gen.go + arm64sveenc.s"},
	{Name: "ZSQSHRNT", Summary: "Saturating signed shift right narrowing by immediate, top",
		Word: 0x45202400, Form: ExtFormShiftImmNarrow, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: SQSHRN (narrowing, immediate); inst_gen.go + arm64sveenc.s"},
	{Name: "ZSQRSHRNB", Summary: "Saturating rounding signed shift right narrowing by immediate, bottom",
		Word: 0x45202800, Form: ExtFormShiftImmNarrow, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: SQRSHRN (narrowing, immediate); inst_gen.go + arm64sveenc.s"},
	{Name: "ZSQRSHRNT", Summary: "Saturating rounding signed shift right narrowing by immediate, top",
		Word: 0x45202c00, Form: ExtFormShiftImmNarrow, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: SQRSHRN (narrowing, immediate); inst_gen.go + arm64sveenc.s"},
	{Name: "ZUQSHRNB", Summary: "Saturating unsigned shift right narrowing by immediate, bottom",
		Word: 0x45203000, Form: ExtFormShiftImmNarrow, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: UQSHRN (narrowing, immediate); inst_gen.go + arm64sveenc.s"},
	{Name: "ZUQSHRNT", Summary: "Saturating unsigned shift right narrowing by immediate, top",
		Word: 0x45203400, Form: ExtFormShiftImmNarrow, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: UQSHRN (narrowing, immediate); inst_gen.go + arm64sveenc.s"},
	{Name: "ZUQRSHRNB", Summary: "Saturating rounding unsigned shift right narrowing by immediate, bottom",
		Word: 0x45203800, Form: ExtFormShiftImmNarrow, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: UQRSHRN (narrowing, immediate); inst_gen.go + arm64sveenc.s"},
	{Name: "ZUQRSHRNT", Summary: "Saturating rounding unsigned shift right narrowing by immediate, top",
		Word: 0x45203c00, Form: ExtFormShiftImmNarrow, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: UQRSHRN (narrowing, immediate); inst_gen.go + arm64sveenc.s"},
	{Name: "ZSSHLLB", Summary: "Signed shift left widening by immediate, bottom",
		Word: 0x4500a000, Form: ExtFormShiftImmWide, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: SSHLL (widening, immediate); inst_gen.go + arm64sveenc.s"},
	{Name: "ZSSHLLT", Summary: "Signed shift left widening by immediate, top",
		Word: 0x4500a400, Form: ExtFormShiftImmWide, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: SSHLL (widening, immediate); inst_gen.go + arm64sveenc.s"},
	{Name: "ZUSHLLB", Summary: "Unsigned shift left widening by immediate, bottom",
		Word: 0x4500a800, Form: ExtFormShiftImmWide, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: USHLL (widening, immediate); inst_gen.go + arm64sveenc.s"},
	{Name: "ZUSHLLT", Summary: "Unsigned shift left widening by immediate, top",
		Word: 0x4500ac00, Form: ExtFormShiftImmWide, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: USHLL (widening, immediate); inst_gen.go + arm64sveenc.s"},
	{Name: "ZSQSHL", Summary: "Saturating signed shift left by immediate, over a governing predicate",
		Word: 0x04068000, Form: ExtFormShiftImmPred, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: SQSHL (immediate, predicated); inst_gen.go + arm64sveenc.s"},
	{Name: "ZSQSHLU", Summary: "Saturating signed shift left by immediate, unsigned bases, over a governing predicate",
		Word: 0x040f8000, Form: ExtFormShiftImmPred, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: SQSHLU (immediate, predicated); inst_gen.go + arm64sveenc.s"},
	{Name: "ZUQSHL", Summary: "Saturating unsigned shift left by immediate, over a governing predicate",
		Word: 0x04078000, Form: ExtFormShiftImmPred, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: UQSHL (immediate, predicated); inst_gen.go + arm64sveenc.s"},
	{Name: "ZSRI", Summary: "Shift right and insert by immediate",
		Word: 0x4500f000, Form: ExtFormShiftImmSame, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: SRI (immediate); inst_gen.go + arm64sveenc.s"},
	{Name: "ZASR", Summary: "Arithmetic shift right by immediate",
		Word: 0x04209000, Form: ExtFormShiftImmSame, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: ASR (immediate, unpredicated) as ZASR; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN asr"},
	{Name: "ZSSRA", Summary: "Signed shift right and accumulate by immediate",
		Word: 0x4500e000, Form: ExtFormShiftImmSame, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: SSRA (immediate); inst_gen.go + arm64sveenc.s"},
	{Name: "ZUSRA", Summary: "Unsigned shift right and accumulate by immediate",
		Word: 0x4500e400, Form: ExtFormShiftImmSame, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: USRA (immediate); inst_gen.go + arm64sveenc.s"},
	{Name: "ZSRSRA", Summary: "Signed rounding shift right and accumulate by immediate",
		Word: 0x4500e800, Form: ExtFormShiftImmSame, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: SRSRA (immediate); inst_gen.go + arm64sveenc.s"},
	{Name: "ZURSRA", Summary: "Unsigned rounding shift right and accumulate by immediate",
		Word: 0x4500ec00, Form: ExtFormShiftImmSame, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: URSRA (immediate); inst_gen.go + arm64sveenc.s"},
	{Name: "ZASR", Summary: "Arithmetic shift right by immediate, over a governing predicate",
		Word: 0x04008000, Form: ExtFormShiftImmPredRight, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: ASR (predicated) as ZASR; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSNC asr"},
	{Name: "ZASRD", Summary: "Arithmetic shift right by immediate, rounding, over a governing predicate",
		Word: 0x04048000, Form: ExtFormShiftImmPredRight, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: ASRD (predicated) as ZASRD; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSNC asrd"},
	{Name: "ZXAR", Summary: "Extract and narrow by immediate from three sources",
		Word: 0x04203400, Form: ExtFormShiftImmXar, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: XAR; inst_gen.go + arm64sveenc.s"},

	// --- the SVE floating-point three-vector families ------------------------
	//
	// The floating-point arithmetic of the SVE FP classes in the Plan 9
	// spellings the toolchain's corpus writes: the destructive predicated
	// binary forms (Zm.T, Zdn.T, Pg/M, Zdn.T), the predicated
	// multiply-accumulates (Za.T, Zn.T, Pg/M, Zda.T) and the unpredicated
	// three-vector forms (Zm.T, Zn.T, Zd.T).  The FP classes size their
	// elements at bits 23..22 with the ladder H=01, S=10, D=11, so every
	// row locks its arrangement and carries the size bits in its own word,
	// the shape the corpus lines of each class pin.  Provenance as above:
	// the toolchain encoding table and its generated corpus, both produced
	// from Arm's official ISA description, and the golden test pins every
	// corpus line of the family.
	{Name: "ZFABD", Summary: "Floating-point absolute difference, merging",
		Word: 0x65488000, Form: ExtFormZPredicatedSource, Arr: ExtArrH, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FABD as ZFABD; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFABD", Summary: "Floating-point absolute difference, merging",
		Word: 0x65888000, Form: ExtFormZPredicatedSource, Arr: ExtArrS, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FABD as ZFABD; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFABD", Summary: "Floating-point absolute difference, merging",
		Word: 0x65c88000, Form: ExtFormZPredicatedSource, Arr: ExtArrD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FABD as ZFABD; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFADD", Summary: "Floating-point add, merging",
		Word: 0x65408000, Form: ExtFormZPredicatedSource, Arr: ExtArrH, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FADD (vectors, predicated) as ZFADD; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFADD", Summary: "Floating-point add, merging",
		Word: 0x65808000, Form: ExtFormZPredicatedSource, Arr: ExtArrS, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FADD (vectors, predicated) as ZFADD; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFADD", Summary: "Floating-point add, merging",
		Word: 0x65c08000, Form: ExtFormZPredicatedSource, Arr: ExtArrD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FADD (vectors, predicated) as ZFADD; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFADDP", Summary: "Floating-point pairwise add, merging",
		Word: 0x64508000, Form: ExtFormZPredicatedSource, Arr: ExtArrH, PgQual: ExtQualMerging, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: FADDP as ZFADDP; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFADDP", Summary: "Floating-point pairwise add, merging",
		Word: 0x64908000, Form: ExtFormZPredicatedSource, Arr: ExtArrS, PgQual: ExtQualMerging, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: FADDP as ZFADDP; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFADDP", Summary: "Floating-point pairwise add, merging",
		Word: 0x64d08000, Form: ExtFormZPredicatedSource, Arr: ExtArrD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: FADDP as ZFADDP; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFAMAX", Summary: "Floating-point maximum of magnitudes, merging",
		Word: 0x654e8000, Form: ExtFormZPredicatedSource, Arr: ExtArrH, PgQual: ExtQualMerging, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FAMAX (predicated, merging), FEAT_FAMINMAX as ZFAMAX; binutils-gdb 2.46.1 aarch64-tbl.h: FAMINMAX_SVE2_INSN famax"},
	{Name: "ZFAMAX", Summary: "Floating-point maximum of magnitudes, merging",
		Word: 0x658e8000, Form: ExtFormZPredicatedSource, Arr: ExtArrS, PgQual: ExtQualMerging, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FAMAX (predicated, merging), FEAT_FAMINMAX as ZFAMAX; binutils-gdb 2.46.1 aarch64-tbl.h: FAMINMAX_SVE2_INSN famax"},
	{Name: "ZFAMAX", Summary: "Floating-point maximum of magnitudes, merging",
		Word: 0x65ce8000, Form: ExtFormZPredicatedSource, Arr: ExtArrD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FAMAX (predicated, merging), FEAT_FAMINMAX as ZFAMAX; binutils-gdb 2.46.1 aarch64-tbl.h: FAMINMAX_SVE2_INSN famax"},
	{Name: "ZFAMIN", Summary: "Floating-point minimum of magnitudes, merging",
		Word: 0x654f8000, Form: ExtFormZPredicatedSource, Arr: ExtArrH, PgQual: ExtQualMerging, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FAMIN (predicated, merging), FEAT_FAMINMAX as ZFAMIN; binutils-gdb 2.46.1 aarch64-tbl.h: FAMINMAX_SVE2_INSN famin"},
	{Name: "ZFAMIN", Summary: "Floating-point minimum of magnitudes, merging",
		Word: 0x658f8000, Form: ExtFormZPredicatedSource, Arr: ExtArrS, PgQual: ExtQualMerging, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FAMIN (predicated, merging), FEAT_FAMINMAX as ZFAMIN; binutils-gdb 2.46.1 aarch64-tbl.h: FAMINMAX_SVE2_INSN famin"},
	{Name: "ZFAMIN", Summary: "Floating-point minimum of magnitudes, merging",
		Word: 0x65cf8000, Form: ExtFormZPredicatedSource, Arr: ExtArrD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FAMIN (predicated, merging), FEAT_FAMINMAX as ZFAMIN; binutils-gdb 2.46.1 aarch64-tbl.h: FAMINMAX_SVE2_INSN famin"},
	{Name: "ZFDIV", Summary: "Floating-point divide, merging",
		Word: 0x654d8000, Form: ExtFormZPredicatedSource, Arr: ExtArrH, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FDIV as ZFDIV; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFDIV", Summary: "Floating-point divide, merging",
		Word: 0x658d8000, Form: ExtFormZPredicatedSource, Arr: ExtArrS, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FDIV as ZFDIV; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFDIV", Summary: "Floating-point divide, merging",
		Word: 0x65cd8000, Form: ExtFormZPredicatedSource, Arr: ExtArrD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FDIV as ZFDIV; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFDIVR", Summary: "Floating-point reversed divide, merging",
		Word: 0x654c8000, Form: ExtFormZPredicatedSource, Arr: ExtArrH, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FDIVR as ZFDIVR; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFDIVR", Summary: "Floating-point reversed divide, merging",
		Word: 0x658c8000, Form: ExtFormZPredicatedSource, Arr: ExtArrS, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FDIVR as ZFDIVR; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFDIVR", Summary: "Floating-point reversed divide, merging",
		Word: 0x65cc8000, Form: ExtFormZPredicatedSource, Arr: ExtArrD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FDIVR as ZFDIVR; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFMAX", Summary: "Floating-point maximum, merging",
		Word: 0x65468000, Form: ExtFormZPredicatedSource, Arr: ExtArrH, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FMAX (vectors) as ZFMAX; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFMAX", Summary: "Floating-point maximum, merging",
		Word: 0x65868000, Form: ExtFormZPredicatedSource, Arr: ExtArrS, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FMAX (vectors) as ZFMAX; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFMAX", Summary: "Floating-point maximum, merging",
		Word: 0x65c68000, Form: ExtFormZPredicatedSource, Arr: ExtArrD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FMAX (vectors) as ZFMAX; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFMAXNM", Summary: "Floating-point maximum number, merging",
		Word: 0x65448000, Form: ExtFormZPredicatedSource, Arr: ExtArrH, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FMAXNM (vectors) as ZFMAXNM; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFMAXNM", Summary: "Floating-point maximum number, merging",
		Word: 0x65848000, Form: ExtFormZPredicatedSource, Arr: ExtArrS, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FMAXNM (vectors) as ZFMAXNM; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFMAXNM", Summary: "Floating-point maximum number, merging",
		Word: 0x65c48000, Form: ExtFormZPredicatedSource, Arr: ExtArrD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FMAXNM (vectors) as ZFMAXNM; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFMAXNMP", Summary: "Floating-point pairwise maximum number, merging",
		Word: 0x64548000, Form: ExtFormZPredicatedSource, Arr: ExtArrH, PgQual: ExtQualMerging, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: FMAXNMP as ZFMAXNMP; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFMAXNMP", Summary: "Floating-point pairwise maximum number, merging",
		Word: 0x64948000, Form: ExtFormZPredicatedSource, Arr: ExtArrS, PgQual: ExtQualMerging, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: FMAXNMP as ZFMAXNMP; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFMAXNMP", Summary: "Floating-point pairwise maximum number, merging",
		Word: 0x64d48000, Form: ExtFormZPredicatedSource, Arr: ExtArrD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: FMAXNMP as ZFMAXNMP; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFMAXP", Summary: "Floating-point pairwise maximum, merging",
		Word: 0x64568000, Form: ExtFormZPredicatedSource, Arr: ExtArrH, PgQual: ExtQualMerging, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: FMAXP as ZFMAXP; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFMAXP", Summary: "Floating-point pairwise maximum, merging",
		Word: 0x64968000, Form: ExtFormZPredicatedSource, Arr: ExtArrS, PgQual: ExtQualMerging, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: FMAXP as ZFMAXP; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFMAXP", Summary: "Floating-point pairwise maximum, merging",
		Word: 0x64d68000, Form: ExtFormZPredicatedSource, Arr: ExtArrD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: FMAXP as ZFMAXP; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFMIN", Summary: "Floating-point minimum, merging",
		Word: 0x65478000, Form: ExtFormZPredicatedSource, Arr: ExtArrH, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FMIN (vectors) as ZFMIN; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFMIN", Summary: "Floating-point minimum, merging",
		Word: 0x65878000, Form: ExtFormZPredicatedSource, Arr: ExtArrS, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FMIN (vectors) as ZFMIN; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFMIN", Summary: "Floating-point minimum, merging",
		Word: 0x65c78000, Form: ExtFormZPredicatedSource, Arr: ExtArrD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FMIN (vectors) as ZFMIN; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFMINNM", Summary: "Floating-point minimum number, merging",
		Word: 0x65458000, Form: ExtFormZPredicatedSource, Arr: ExtArrH, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FMINNM (vectors) as ZFMINNM; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFMINNM", Summary: "Floating-point minimum number, merging",
		Word: 0x65858000, Form: ExtFormZPredicatedSource, Arr: ExtArrS, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FMINNM (vectors) as ZFMINNM; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFMINNM", Summary: "Floating-point minimum number, merging",
		Word: 0x65c58000, Form: ExtFormZPredicatedSource, Arr: ExtArrD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FMINNM (vectors) as ZFMINNM; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFMINNMP", Summary: "Floating-point pairwise minimum number, merging",
		Word: 0x64558000, Form: ExtFormZPredicatedSource, Arr: ExtArrH, PgQual: ExtQualMerging, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: FMINNMP as ZFMINNMP; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFMINNMP", Summary: "Floating-point pairwise minimum number, merging",
		Word: 0x64958000, Form: ExtFormZPredicatedSource, Arr: ExtArrS, PgQual: ExtQualMerging, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: FMINNMP as ZFMINNMP; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFMINNMP", Summary: "Floating-point pairwise minimum number, merging",
		Word: 0x64d58000, Form: ExtFormZPredicatedSource, Arr: ExtArrD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: FMINNMP as ZFMINNMP; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFMINP", Summary: "Floating-point pairwise minimum, merging",
		Word: 0x64578000, Form: ExtFormZPredicatedSource, Arr: ExtArrH, PgQual: ExtQualMerging, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: FMINP as ZFMINP; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFMINP", Summary: "Floating-point pairwise minimum, merging",
		Word: 0x64978000, Form: ExtFormZPredicatedSource, Arr: ExtArrS, PgQual: ExtQualMerging, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: FMINP as ZFMINP; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFMINP", Summary: "Floating-point pairwise minimum, merging",
		Word: 0x64d78000, Form: ExtFormZPredicatedSource, Arr: ExtArrD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: FMINP as ZFMINP; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFMUL", Summary: "Floating-point multiply, merging",
		Word: 0x65428000, Form: ExtFormZPredicatedSource, Arr: ExtArrH, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FMUL (vectors, predicated) as ZFMUL; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFMUL", Summary: "Floating-point multiply, merging",
		Word: 0x65828000, Form: ExtFormZPredicatedSource, Arr: ExtArrS, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FMUL (vectors, predicated) as ZFMUL; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFMUL", Summary: "Floating-point multiply, merging",
		Word: 0x65c28000, Form: ExtFormZPredicatedSource, Arr: ExtArrD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FMUL (vectors, predicated) as ZFMUL; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFMULX", Summary: "Floating-point multiply-extended, merging",
		Word: 0x654a8000, Form: ExtFormZPredicatedSource, Arr: ExtArrH, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FMULX as ZFMULX; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFMULX", Summary: "Floating-point multiply-extended, merging",
		Word: 0x658a8000, Form: ExtFormZPredicatedSource, Arr: ExtArrS, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FMULX as ZFMULX; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFMULX", Summary: "Floating-point multiply-extended, merging",
		Word: 0x65ca8000, Form: ExtFormZPredicatedSource, Arr: ExtArrD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FMULX as ZFMULX; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFSCALE", Summary: "Floating-point scale by a power of two, merging",
		Word: 0x65498000, Form: ExtFormZPredicatedSource, Arr: ExtArrH, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FSCALE as ZFSCALE; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFSCALE", Summary: "Floating-point scale by a power of two, merging",
		Word: 0x65898000, Form: ExtFormZPredicatedSource, Arr: ExtArrS, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FSCALE as ZFSCALE; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFSCALE", Summary: "Floating-point scale by a power of two, merging",
		Word: 0x65c98000, Form: ExtFormZPredicatedSource, Arr: ExtArrD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FSCALE as ZFSCALE; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFSUB", Summary: "Floating-point subtract, merging",
		Word: 0x65418000, Form: ExtFormZPredicatedSource, Arr: ExtArrH, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FSUB (vectors, predicated) as ZFSUB; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFSUB", Summary: "Floating-point subtract, merging",
		Word: 0x65818000, Form: ExtFormZPredicatedSource, Arr: ExtArrS, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FSUB (vectors, predicated) as ZFSUB; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFSUB", Summary: "Floating-point subtract, merging",
		Word: 0x65c18000, Form: ExtFormZPredicatedSource, Arr: ExtArrD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FSUB (vectors, predicated) as ZFSUB; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFSUBR", Summary: "Floating-point reversed subtract, merging",
		Word: 0x65438000, Form: ExtFormZPredicatedSource, Arr: ExtArrH, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FSUBR (vectors) as ZFSUBR; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFSUBR", Summary: "Floating-point reversed subtract, merging",
		Word: 0x65838000, Form: ExtFormZPredicatedSource, Arr: ExtArrS, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FSUBR (vectors) as ZFSUBR; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFSUBR", Summary: "Floating-point reversed subtract, merging",
		Word: 0x65c38000, Form: ExtFormZPredicatedSource, Arr: ExtArrD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FSUBR (vectors) as ZFSUBR; inst_gen.go + arm64sveenc.s"},

	// The predicated floating-point unary forms, Zn.T, Pg/M or Pg/Z, Zd.T,
	// one row per size and qualifier: the two spellings are two words of the
	// class, not one word with a bit the qualifier flips.  The FRINT32/64
	// family takes .S and .D alone, its size a single bit whose seat the
	// qualifier picks, and FLOGB's pair sits under bits 18..17 in the
	// merging word and 14..13 in the zeroing one; every other row of the
	// block sizes at bits 23..22 like the binary family above.  The zeroing
	// spellings and the whole FRINT32/64 family carry the encodings the
	// current ISA description gives them, the FEAT_SVE2p2 re-encoding the
	// toolchain's table and corpus already generate and the SVE2.2-era
	// hardware decodes.
	{Name: "ZFABS", Summary: "Floating-point absolute value, merging",
		Word: 0x045ca000, Form: ExtFormZUnary, Arr: ExtArrH, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FABS as ZFABS; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFABS", Summary: "Floating-point absolute value, merging",
		Word: 0x049ca000, Form: ExtFormZUnary, Arr: ExtArrS, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FABS as ZFABS; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFABS", Summary: "Floating-point absolute value, merging",
		Word: 0x04dca000, Form: ExtFormZUnary, Arr: ExtArrD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FABS as ZFABS; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFABS", Summary: "Floating-point absolute value, zeroing",
		Word: 0x044ca000, Form: ExtFormZUnary, Arr: ExtArrH, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FABS (predicated, zeroing) as ZFABS; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p2_SME2p2_INSN fabs"},
	{Name: "ZFABS", Summary: "Floating-point absolute value, zeroing",
		Word: 0x048ca000, Form: ExtFormZUnary, Arr: ExtArrS, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FABS (predicated, zeroing) as ZFABS; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p2_SME2p2_INSN fabs"},
	{Name: "ZFABS", Summary: "Floating-point absolute value, zeroing",
		Word: 0x04cca000, Form: ExtFormZUnary, Arr: ExtArrD, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FABS (predicated, zeroing) as ZFABS; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p2_SME2p2_INSN fabs"},
	{Name: "ZFNEG", Summary: "Floating-point negate, merging",
		Word: 0x045da000, Form: ExtFormZUnary, Arr: ExtArrH, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FNEG as ZFNEG; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFNEG", Summary: "Floating-point negate, merging",
		Word: 0x049da000, Form: ExtFormZUnary, Arr: ExtArrS, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FNEG as ZFNEG; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFNEG", Summary: "Floating-point negate, merging",
		Word: 0x04dda000, Form: ExtFormZUnary, Arr: ExtArrD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FNEG as ZFNEG; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFNEG", Summary: "Floating-point negate, zeroing",
		Word: 0x044da000, Form: ExtFormZUnary, Arr: ExtArrH, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FNEG (predicated, zeroing) as ZFNEG; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p2_SME2p2_INSN fneg"},
	{Name: "ZFNEG", Summary: "Floating-point negate, zeroing",
		Word: 0x048da000, Form: ExtFormZUnary, Arr: ExtArrS, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FNEG (predicated, zeroing) as ZFNEG; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p2_SME2p2_INSN fneg"},
	{Name: "ZFNEG", Summary: "Floating-point negate, zeroing",
		Word: 0x04cda000, Form: ExtFormZUnary, Arr: ExtArrD, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FNEG (predicated, zeroing) as ZFNEG; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p2_SME2p2_INSN fneg"},
	{Name: "ZFSQRT", Summary: "Floating-point square root, merging",
		Word: 0x654da000, Form: ExtFormZUnary, Arr: ExtArrH, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FSQRT as ZFSQRT; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFSQRT", Summary: "Floating-point square root, merging",
		Word: 0x658da000, Form: ExtFormZUnary, Arr: ExtArrS, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FSQRT as ZFSQRT; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFSQRT", Summary: "Floating-point square root, merging",
		Word: 0x65cda000, Form: ExtFormZUnary, Arr: ExtArrD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FSQRT as ZFSQRT; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFSQRT", Summary: "Floating-point square root, zeroing",
		Word: 0x645ba000, Form: ExtFormZUnary, Arr: ExtArrH, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FSQRT (predicated, zeroing) as ZFSQRT; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p2_SME2p2_INSN fsqrt"},
	{Name: "ZFSQRT", Summary: "Floating-point square root, zeroing",
		Word: 0x649ba000, Form: ExtFormZUnary, Arr: ExtArrS, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FSQRT (predicated, zeroing) as ZFSQRT; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p2_SME2p2_INSN fsqrt"},
	{Name: "ZFSQRT", Summary: "Floating-point square root, zeroing",
		Word: 0x64dba000, Form: ExtFormZUnary, Arr: ExtArrD, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FSQRT (predicated, zeroing) as ZFSQRT; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p2_SME2p2_INSN fsqrt"},
	{Name: "ZFRECPX", Summary: "Floating-point reciprocal exponent, merging",
		Word: 0x654ca000, Form: ExtFormZUnary, Arr: ExtArrH, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FRECPX as ZFRECPX; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFRECPX", Summary: "Floating-point reciprocal exponent, merging",
		Word: 0x658ca000, Form: ExtFormZUnary, Arr: ExtArrS, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FRECPX as ZFRECPX; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFRECPX", Summary: "Floating-point reciprocal exponent, merging",
		Word: 0x65cca000, Form: ExtFormZUnary, Arr: ExtArrD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FRECPX as ZFRECPX; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFRECPX", Summary: "Floating-point reciprocal exponent, zeroing",
		Word: 0x645b8000, Form: ExtFormZUnary, Arr: ExtArrH, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FRECPX (predicated, zeroing) as ZFRECPX; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p2_SME2p2_INSN frecpx"},
	{Name: "ZFRECPX", Summary: "Floating-point reciprocal exponent, zeroing",
		Word: 0x649b8000, Form: ExtFormZUnary, Arr: ExtArrS, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FRECPX (predicated, zeroing) as ZFRECPX; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p2_SME2p2_INSN frecpx"},
	{Name: "ZFRECPX", Summary: "Floating-point reciprocal exponent, zeroing",
		Word: 0x64db8000, Form: ExtFormZUnary, Arr: ExtArrD, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FRECPX (predicated, zeroing) as ZFRECPX; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p2_SME2p2_INSN frecpx"},
	{Name: "ZFLOGB", Summary: "Floating-point base-2 logarithm, merging",
		Word: 0x651aa000, Form: ExtFormZUnary, Arr: ExtArrH, PgQual: ExtQualMerging, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: FLOGB as ZFLOGB; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFLOGB", Summary: "Floating-point base-2 logarithm, merging",
		Word: 0x651ca000, Form: ExtFormZUnary, Arr: ExtArrS, PgQual: ExtQualMerging, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: FLOGB as ZFLOGB; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFLOGB", Summary: "Floating-point base-2 logarithm, merging",
		Word: 0x651ea000, Form: ExtFormZUnary, Arr: ExtArrD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: FLOGB as ZFLOGB; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFLOGB", Summary: "Floating-point base-2 logarithm, zeroing",
		Word: 0x641ea000, Form: ExtFormZUnary, Arr: ExtArrH, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FLOGB (predicated, zeroing) as ZFLOGB; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p2_SME2p2_INSN flogb"},
	{Name: "ZFLOGB", Summary: "Floating-point base-2 logarithm, zeroing",
		Word: 0x641ec000, Form: ExtFormZUnary, Arr: ExtArrS, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FLOGB (predicated, zeroing) as ZFLOGB; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p2_SME2p2_INSN flogb"},
	{Name: "ZFLOGB", Summary: "Floating-point base-2 logarithm, zeroing",
		Word: 0x641ee000, Form: ExtFormZUnary, Arr: ExtArrD, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FLOGB (predicated, zeroing) as ZFLOGB; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p2_SME2p2_INSN flogb"},
	{Name: "ZFRINTA", Summary: "Floating-point round to nearest with ties away, merging",
		Word: 0x6544a000, Form: ExtFormZUnary, Arr: ExtArrH, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FRINTA as ZFRINTA; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFRINTA", Summary: "Floating-point round to nearest with ties away, merging",
		Word: 0x6584a000, Form: ExtFormZUnary, Arr: ExtArrS, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FRINTA as ZFRINTA; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFRINTA", Summary: "Floating-point round to nearest with ties away, merging",
		Word: 0x65c4a000, Form: ExtFormZUnary, Arr: ExtArrD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FRINTA as ZFRINTA; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFRINTA", Summary: "Floating-point round to nearest with ties away, zeroing",
		Word: 0x64598000, Form: ExtFormZUnary, Arr: ExtArrH, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FRINTA (predicated, zeroing) as ZFRINTA; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p2_SME2p2_INSN frinta"},
	{Name: "ZFRINTA", Summary: "Floating-point round to nearest with ties away, zeroing",
		Word: 0x64998000, Form: ExtFormZUnary, Arr: ExtArrS, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FRINTA (predicated, zeroing) as ZFRINTA; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p2_SME2p2_INSN frinta"},
	{Name: "ZFRINTA", Summary: "Floating-point round to nearest with ties away, zeroing",
		Word: 0x64d98000, Form: ExtFormZUnary, Arr: ExtArrD, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FRINTA (predicated, zeroing) as ZFRINTA; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p2_SME2p2_INSN frinta"},
	{Name: "ZFRINTI", Summary: "Floating-point round using the current mode, merging",
		Word: 0x6547a000, Form: ExtFormZUnary, Arr: ExtArrH, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FRINTI as ZFRINTI; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFRINTI", Summary: "Floating-point round using the current mode, merging",
		Word: 0x6587a000, Form: ExtFormZUnary, Arr: ExtArrS, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FRINTI as ZFRINTI; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFRINTI", Summary: "Floating-point round using the current mode, merging",
		Word: 0x65c7a000, Form: ExtFormZUnary, Arr: ExtArrD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FRINTI as ZFRINTI; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFRINTI", Summary: "Floating-point round using the current mode, zeroing",
		Word: 0x6459e000, Form: ExtFormZUnary, Arr: ExtArrH, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FRINTI (predicated, zeroing) as ZFRINTI; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p2_SME2p2_INSN frinti"},
	{Name: "ZFRINTI", Summary: "Floating-point round using the current mode, zeroing",
		Word: 0x6499e000, Form: ExtFormZUnary, Arr: ExtArrS, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FRINTI (predicated, zeroing) as ZFRINTI; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p2_SME2p2_INSN frinti"},
	{Name: "ZFRINTI", Summary: "Floating-point round using the current mode, zeroing",
		Word: 0x64d9e000, Form: ExtFormZUnary, Arr: ExtArrD, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FRINTI (predicated, zeroing) as ZFRINTI; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p2_SME2p2_INSN frinti"},
	{Name: "ZFRINTM", Summary: "Floating-point round toward minus infinity, merging",
		Word: 0x6542a000, Form: ExtFormZUnary, Arr: ExtArrH, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FRINTM as ZFRINTM; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFRINTM", Summary: "Floating-point round toward minus infinity, merging",
		Word: 0x6582a000, Form: ExtFormZUnary, Arr: ExtArrS, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FRINTM as ZFRINTM; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFRINTM", Summary: "Floating-point round toward minus infinity, merging",
		Word: 0x65c2a000, Form: ExtFormZUnary, Arr: ExtArrD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FRINTM as ZFRINTM; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFRINTM", Summary: "Floating-point round toward minus infinity, zeroing",
		Word: 0x6458c000, Form: ExtFormZUnary, Arr: ExtArrH, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FRINTM (predicated, zeroing) as ZFRINTM; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p2_SME2p2_INSN frintm"},
	{Name: "ZFRINTM", Summary: "Floating-point round toward minus infinity, zeroing",
		Word: 0x6498c000, Form: ExtFormZUnary, Arr: ExtArrS, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FRINTM (predicated, zeroing) as ZFRINTM; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p2_SME2p2_INSN frintm"},
	{Name: "ZFRINTM", Summary: "Floating-point round toward minus infinity, zeroing",
		Word: 0x64d8c000, Form: ExtFormZUnary, Arr: ExtArrD, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FRINTM (predicated, zeroing) as ZFRINTM; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p2_SME2p2_INSN frintm"},
	{Name: "ZFRINTN", Summary: "Floating-point round to nearest with ties to even, merging",
		Word: 0x6540a000, Form: ExtFormZUnary, Arr: ExtArrH, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FRINTN as ZFRINTN; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFRINTN", Summary: "Floating-point round to nearest with ties to even, merging",
		Word: 0x6580a000, Form: ExtFormZUnary, Arr: ExtArrS, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FRINTN as ZFRINTN; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFRINTN", Summary: "Floating-point round to nearest with ties to even, merging",
		Word: 0x65c0a000, Form: ExtFormZUnary, Arr: ExtArrD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FRINTN as ZFRINTN; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFRINTN", Summary: "Floating-point round to nearest with ties to even, zeroing",
		Word: 0x64588000, Form: ExtFormZUnary, Arr: ExtArrH, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FRINTN (predicated, zeroing) as ZFRINTN; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p2_SME2p2_INSN frintn"},
	{Name: "ZFRINTN", Summary: "Floating-point round to nearest with ties to even, zeroing",
		Word: 0x64988000, Form: ExtFormZUnary, Arr: ExtArrS, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FRINTN (predicated, zeroing) as ZFRINTN; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p2_SME2p2_INSN frintn"},
	{Name: "ZFRINTN", Summary: "Floating-point round to nearest with ties to even, zeroing",
		Word: 0x64d88000, Form: ExtFormZUnary, Arr: ExtArrD, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FRINTN (predicated, zeroing) as ZFRINTN; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p2_SME2p2_INSN frintn"},
	{Name: "ZFRINTP", Summary: "Floating-point round toward plus infinity, merging",
		Word: 0x6541a000, Form: ExtFormZUnary, Arr: ExtArrH, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FRINTP as ZFRINTP; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFRINTP", Summary: "Floating-point round toward plus infinity, merging",
		Word: 0x6581a000, Form: ExtFormZUnary, Arr: ExtArrS, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FRINTP as ZFRINTP; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFRINTP", Summary: "Floating-point round toward plus infinity, merging",
		Word: 0x65c1a000, Form: ExtFormZUnary, Arr: ExtArrD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FRINTP as ZFRINTP; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFRINTP", Summary: "Floating-point round toward plus infinity, zeroing",
		Word: 0x6458a000, Form: ExtFormZUnary, Arr: ExtArrH, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FRINTP (predicated, zeroing) as ZFRINTP; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p2_SME2p2_INSN frintp"},
	{Name: "ZFRINTP", Summary: "Floating-point round toward plus infinity, zeroing",
		Word: 0x6498a000, Form: ExtFormZUnary, Arr: ExtArrS, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FRINTP (predicated, zeroing) as ZFRINTP; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p2_SME2p2_INSN frintp"},
	{Name: "ZFRINTP", Summary: "Floating-point round toward plus infinity, zeroing",
		Word: 0x64d8a000, Form: ExtFormZUnary, Arr: ExtArrD, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FRINTP (predicated, zeroing) as ZFRINTP; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p2_SME2p2_INSN frintp"},
	{Name: "ZFRINTX", Summary: "Floating-point round using the current mode, inexact, merging",
		Word: 0x6546a000, Form: ExtFormZUnary, Arr: ExtArrH, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FRINTX as ZFRINTX; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFRINTX", Summary: "Floating-point round using the current mode, inexact, merging",
		Word: 0x6586a000, Form: ExtFormZUnary, Arr: ExtArrS, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FRINTX as ZFRINTX; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFRINTX", Summary: "Floating-point round using the current mode, inexact, merging",
		Word: 0x65c6a000, Form: ExtFormZUnary, Arr: ExtArrD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FRINTX as ZFRINTX; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFRINTX", Summary: "Floating-point round using the current mode, inexact, zeroing",
		Word: 0x6459c000, Form: ExtFormZUnary, Arr: ExtArrH, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FRINTX (predicated, zeroing) as ZFRINTX; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p2_SME2p2_INSN frintx"},
	{Name: "ZFRINTX", Summary: "Floating-point round using the current mode, inexact, zeroing",
		Word: 0x6499c000, Form: ExtFormZUnary, Arr: ExtArrS, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FRINTX (predicated, zeroing) as ZFRINTX; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p2_SME2p2_INSN frintx"},
	{Name: "ZFRINTX", Summary: "Floating-point round using the current mode, inexact, zeroing",
		Word: 0x64d9c000, Form: ExtFormZUnary, Arr: ExtArrD, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FRINTX (predicated, zeroing) as ZFRINTX; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p2_SME2p2_INSN frintx"},
	{Name: "ZFRINTZ", Summary: "Floating-point round toward zero, merging",
		Word: 0x6543a000, Form: ExtFormZUnary, Arr: ExtArrH, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FRINTZ as ZFRINTZ; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFRINTZ", Summary: "Floating-point round toward zero, merging",
		Word: 0x6583a000, Form: ExtFormZUnary, Arr: ExtArrS, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FRINTZ as ZFRINTZ; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFRINTZ", Summary: "Floating-point round toward zero, merging",
		Word: 0x65c3a000, Form: ExtFormZUnary, Arr: ExtArrD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FRINTZ as ZFRINTZ; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFRINTZ", Summary: "Floating-point round toward zero, zeroing",
		Word: 0x6458e000, Form: ExtFormZUnary, Arr: ExtArrH, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FRINTZ (predicated, zeroing) as ZFRINTZ; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p2_SME2p2_INSN frintz"},
	{Name: "ZFRINTZ", Summary: "Floating-point round toward zero, zeroing",
		Word: 0x6498e000, Form: ExtFormZUnary, Arr: ExtArrS, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FRINTZ (predicated, zeroing) as ZFRINTZ; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p2_SME2p2_INSN frintz"},
	{Name: "ZFRINTZ", Summary: "Floating-point round toward zero, zeroing",
		Word: 0x64d8e000, Form: ExtFormZUnary, Arr: ExtArrD, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FRINTZ (predicated, zeroing) as ZFRINTZ; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p2_SME2p2_INSN frintz"},
	{Name: "ZFRINT32X", Summary: "Floating-point round to 32-bit precision, exact, merging",
		Word: 0x6511a000, Form: ExtFormZUnary, Arr: ExtArrS, PgQual: ExtQualMerging, Feature: ExtFeatureSVE2p2,
		Ref: "FRINT32X (vectors) as ZFRINT32X, the FEAT_SVE2p2 re-encoding; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFRINT32X", Summary: "Floating-point round to 32-bit precision, exact, merging",
		Word: 0x6513a000, Form: ExtFormZUnary, Arr: ExtArrD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE2p2,
		Ref: "FRINT32X (vectors) as ZFRINT32X, the FEAT_SVE2p2 re-encoding; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFRINT32X", Summary: "Floating-point round to 32-bit precision, exact, zeroing",
		Word: 0x641ca000, Form: ExtFormZUnary, Arr: ExtArrS, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2,
		Ref: "FRINT32X (vectors) as ZFRINT32X, the FEAT_SVE2p2 re-encoding; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFRINT32X", Summary: "Floating-point round to 32-bit precision, exact, zeroing",
		Word: 0x641ce000, Form: ExtFormZUnary, Arr: ExtArrD, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2,
		Ref: "FRINT32X (vectors) as ZFRINT32X, the FEAT_SVE2p2 re-encoding; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFRINT32Z", Summary: "Floating-point round to 32-bit precision, merging",
		Word: 0x6510a000, Form: ExtFormZUnary, Arr: ExtArrS, PgQual: ExtQualMerging, Feature: ExtFeatureSVE2p2,
		Ref: "FRINT32Z (vectors) as ZFRINT32Z, the FEAT_SVE2p2 re-encoding; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFRINT32Z", Summary: "Floating-point round to 32-bit precision, merging",
		Word: 0x6512a000, Form: ExtFormZUnary, Arr: ExtArrD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE2p2,
		Ref: "FRINT32Z (vectors) as ZFRINT32Z, the FEAT_SVE2p2 re-encoding; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFRINT32Z", Summary: "Floating-point round to 32-bit precision, zeroing",
		Word: 0x641c8000, Form: ExtFormZUnary, Arr: ExtArrS, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2,
		Ref: "FRINT32Z (vectors) as ZFRINT32Z, the FEAT_SVE2p2 re-encoding; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFRINT32Z", Summary: "Floating-point round to 32-bit precision, zeroing",
		Word: 0x641cc000, Form: ExtFormZUnary, Arr: ExtArrD, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2,
		Ref: "FRINT32Z (vectors) as ZFRINT32Z, the FEAT_SVE2p2 re-encoding; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFRINT64X", Summary: "Floating-point round to 64-bit precision, exact, merging",
		Word: 0x6515a000, Form: ExtFormZUnary, Arr: ExtArrS, PgQual: ExtQualMerging, Feature: ExtFeatureSVE2p2,
		Ref: "FRINT64X (vectors) as ZFRINT64X, the FEAT_SVE2p2 re-encoding; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFRINT64X", Summary: "Floating-point round to 64-bit precision, exact, merging",
		Word: 0x6517a000, Form: ExtFormZUnary, Arr: ExtArrD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE2p2,
		Ref: "FRINT64X (vectors) as ZFRINT64X, the FEAT_SVE2p2 re-encoding; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFRINT64X", Summary: "Floating-point round to 64-bit precision, exact, zeroing",
		Word: 0x641da000, Form: ExtFormZUnary, Arr: ExtArrS, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2,
		Ref: "FRINT64X (vectors) as ZFRINT64X, the FEAT_SVE2p2 re-encoding; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFRINT64X", Summary: "Floating-point round to 64-bit precision, exact, zeroing",
		Word: 0x641de000, Form: ExtFormZUnary, Arr: ExtArrD, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2,
		Ref: "FRINT64X (vectors) as ZFRINT64X, the FEAT_SVE2p2 re-encoding; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFRINT64Z", Summary: "Floating-point round to 64-bit precision, merging",
		Word: 0x6514a000, Form: ExtFormZUnary, Arr: ExtArrS, PgQual: ExtQualMerging, Feature: ExtFeatureSVE2p2,
		Ref: "FRINT64Z (vectors) as ZFRINT64Z, the FEAT_SVE2p2 re-encoding; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFRINT64Z", Summary: "Floating-point round to 64-bit precision, merging",
		Word: 0x6516a000, Form: ExtFormZUnary, Arr: ExtArrD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE2p2,
		Ref: "FRINT64Z (vectors) as ZFRINT64Z, the FEAT_SVE2p2 re-encoding; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFRINT64Z", Summary: "Floating-point round to 64-bit precision, zeroing",
		Word: 0x641d8000, Form: ExtFormZUnary, Arr: ExtArrS, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2,
		Ref: "FRINT64Z (vectors) as ZFRINT64Z, the FEAT_SVE2p2 re-encoding; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFRINT64Z", Summary: "Floating-point round to 64-bit precision, zeroing",
		Word: 0x641dc000, Form: ExtFormZUnary, Arr: ExtArrD, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2,
		Ref: "FRINT64Z (vectors) as ZFRINT64Z, the FEAT_SVE2p2 re-encoding; inst_gen.go + arm64sveenc.s"},

	// The unpredicated floating-point reciprocal estimates and the
	// exponential accelerator: Zn.T, Zd.T pairs, one row per size.
	{Name: "ZFRECPE", Summary: "Floating-point reciprocal estimate",
		Word: 0x654e3000, Form: ExtFormZMove, Arr: ExtArrH, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FRECPE as ZFRECPE; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFRECPE", Summary: "Floating-point reciprocal estimate",
		Word: 0x658e3000, Form: ExtFormZMove, Arr: ExtArrS, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FRECPE as ZFRECPE; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFRECPE", Summary: "Floating-point reciprocal estimate",
		Word: 0x65ce3000, Form: ExtFormZMove, Arr: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FRECPE as ZFRECPE; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFRSQRTE", Summary: "Floating-point reciprocal square-root estimate",
		Word: 0x654f3000, Form: ExtFormZMove, Arr: ExtArrH, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FRSQRTE as ZFRSQRTE; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFRSQRTE", Summary: "Floating-point reciprocal square-root estimate",
		Word: 0x658f3000, Form: ExtFormZMove, Arr: ExtArrS, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FRSQRTE as ZFRSQRTE; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFRSQRTE", Summary: "Floating-point reciprocal square-root estimate",
		Word: 0x65cf3000, Form: ExtFormZMove, Arr: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FRSQRTE as ZFRSQRTE; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFEXPA", Summary: "Floating-point exponential accelerator",
		Word: 0x0460b800, Form: ExtFormZMove, Arr: ExtArrH, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FEXPA as ZFEXPA; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFEXPA", Summary: "Floating-point exponential accelerator",
		Word: 0x04a0b800, Form: ExtFormZMove, Arr: ExtArrS, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FEXPA as ZFEXPA; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFEXPA", Summary: "Floating-point exponential accelerator",
		Word: 0x04e0b800, Form: ExtFormZMove, Arr: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FEXPA as ZFEXPA; inst_gen.go + arm64sveenc.s"},

	// The floating-point compares to a predicate destination: Zm.T, Zn.T,
	// Pg/Z, Pd.T, one row per size, the same shape the integer compares
	// take with the size bits of the FP ladder baked into the word.
	{Name: "ZFACGE", Summary: "Compare absolute values greater or equal, writing a zeroing predicate",
		Word: 0x6540c010, Form: ExtFormCompare, Arr: ExtArrH, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FACGE as ZFACGE; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFACGE", Summary: "Compare absolute values greater or equal, writing a zeroing predicate",
		Word: 0x6580c010, Form: ExtFormCompare, Arr: ExtArrS, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FACGE as ZFACGE; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFACGE", Summary: "Compare absolute values greater or equal, writing a zeroing predicate",
		Word: 0x65c0c010, Form: ExtFormCompare, Arr: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FACGE as ZFACGE; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFACGT", Summary: "Compare absolute values greater, writing a zeroing predicate",
		Word: 0x6540e010, Form: ExtFormCompare, Arr: ExtArrH, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FACGT as ZFACGT; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFACGT", Summary: "Compare absolute values greater, writing a zeroing predicate",
		Word: 0x6580e010, Form: ExtFormCompare, Arr: ExtArrS, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FACGT as ZFACGT; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFACGT", Summary: "Compare absolute values greater, writing a zeroing predicate",
		Word: 0x65c0e010, Form: ExtFormCompare, Arr: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FACGT as ZFACGT; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFCMEQ", Summary: "Compare equal, writing a zeroing predicate",
		Word: 0x65406000, Form: ExtFormCompare, Arr: ExtArrH, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FCMEQ (vectors) as ZFCMEQ; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFCMEQ", Summary: "Compare equal, writing a zeroing predicate",
		Word: 0x65806000, Form: ExtFormCompare, Arr: ExtArrS, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FCMEQ (vectors) as ZFCMEQ; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFCMEQ", Summary: "Compare equal, writing a zeroing predicate",
		Word: 0x65c06000, Form: ExtFormCompare, Arr: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FCMEQ (vectors) as ZFCMEQ; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFCMGE", Summary: "Compare greater or equal, writing a zeroing predicate",
		Word: 0x65404000, Form: ExtFormCompare, Arr: ExtArrH, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FCMGE (vectors) as ZFCMGE; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFCMGE", Summary: "Compare greater or equal, writing a zeroing predicate",
		Word: 0x65804000, Form: ExtFormCompare, Arr: ExtArrS, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FCMGE (vectors) as ZFCMGE; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFCMGE", Summary: "Compare greater or equal, writing a zeroing predicate",
		Word: 0x65c04000, Form: ExtFormCompare, Arr: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FCMGE (vectors) as ZFCMGE; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFCMGT", Summary: "Compare greater, writing a zeroing predicate",
		Word: 0x65404010, Form: ExtFormCompare, Arr: ExtArrH, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FCMGT (vectors) as ZFCMGT; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFCMGT", Summary: "Compare greater, writing a zeroing predicate",
		Word: 0x65804010, Form: ExtFormCompare, Arr: ExtArrS, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FCMGT (vectors) as ZFCMGT; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFCMGT", Summary: "Compare greater, writing a zeroing predicate",
		Word: 0x65c04010, Form: ExtFormCompare, Arr: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FCMGT (vectors) as ZFCMGT; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFCMNE", Summary: "Compare not equal, writing a zeroing predicate",
		Word: 0x65406010, Form: ExtFormCompare, Arr: ExtArrH, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FCMNE (vectors) as ZFCMNE; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFCMNE", Summary: "Compare not equal, writing a zeroing predicate",
		Word: 0x65806010, Form: ExtFormCompare, Arr: ExtArrS, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FCMNE (vectors) as ZFCMNE; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFCMNE", Summary: "Compare not equal, writing a zeroing predicate",
		Word: 0x65c06010, Form: ExtFormCompare, Arr: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FCMNE (vectors) as ZFCMNE; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFCMUO", Summary: "Compare unordered, writing a zeroing predicate",
		Word: 0x6540c000, Form: ExtFormCompare, Arr: ExtArrH, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FCMUO as ZFCMUO; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFCMUO", Summary: "Compare unordered, writing a zeroing predicate",
		Word: 0x6580c000, Form: ExtFormCompare, Arr: ExtArrS, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FCMUO as ZFCMUO; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFCMUO", Summary: "Compare unordered, writing a zeroing predicate",
		Word: 0x65c0c000, Form: ExtFormCompare, Arr: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FCMUO as ZFCMUO; inst_gen.go + arm64sveenc.s"},

	// The predicated floating-point multiply-accumulates: the addend-writing
	// FMAD family and the destructive FMLA family, one row per size.
	{Name: "ZFMAD", Summary: "Fused floating-point multiply-add, writing the multiplicand",
		Word: 0x65608000, Form: ExtFormMulAcc, PgQual: ExtQualMerging, Arr: ExtArrH, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FMAD as ZFMAD; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFMAD", Summary: "Fused floating-point multiply-add, writing the multiplicand",
		Word: 0x65a08000, Form: ExtFormMulAcc, PgQual: ExtQualMerging, Arr: ExtArrS, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FMAD as ZFMAD; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFMAD", Summary: "Fused floating-point multiply-add, writing the multiplicand",
		Word: 0x65e08000, Form: ExtFormMulAcc, PgQual: ExtQualMerging, Arr: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FMAD as ZFMAD; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFMSB", Summary: "Fused floating-point multiply-subtract, writing the multiplicand",
		Word: 0x6560a000, Form: ExtFormMulAcc, PgQual: ExtQualMerging, Arr: ExtArrH, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FMSB as ZFMSB; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFMSB", Summary: "Fused floating-point multiply-subtract, writing the multiplicand",
		Word: 0x65a0a000, Form: ExtFormMulAcc, PgQual: ExtQualMerging, Arr: ExtArrS, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FMSB as ZFMSB; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFMSB", Summary: "Fused floating-point multiply-subtract, writing the multiplicand",
		Word: 0x65e0a000, Form: ExtFormMulAcc, PgQual: ExtQualMerging, Arr: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FMSB as ZFMSB; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFNMAD", Summary: "Fused negated floating-point multiply-add, writing the multiplicand",
		Word: 0x6560c000, Form: ExtFormMulAcc, PgQual: ExtQualMerging, Arr: ExtArrH, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FNMAD as ZFNMAD; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFNMAD", Summary: "Fused negated floating-point multiply-add, writing the multiplicand",
		Word: 0x65a0c000, Form: ExtFormMulAcc, PgQual: ExtQualMerging, Arr: ExtArrS, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FNMAD as ZFNMAD; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFNMAD", Summary: "Fused negated floating-point multiply-add, writing the multiplicand",
		Word: 0x65e0c000, Form: ExtFormMulAcc, PgQual: ExtQualMerging, Arr: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FNMAD as ZFNMAD; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFNMSB", Summary: "Fused negated floating-point multiply-subtract, writing the multiplicand",
		Word: 0x6560e000, Form: ExtFormMulAcc, PgQual: ExtQualMerging, Arr: ExtArrH, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FNMSB as ZFNMSB; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFNMSB", Summary: "Fused negated floating-point multiply-subtract, writing the multiplicand",
		Word: 0x65a0e000, Form: ExtFormMulAcc, PgQual: ExtQualMerging, Arr: ExtArrS, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FNMSB as ZFNMSB; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFNMSB", Summary: "Fused negated floating-point multiply-subtract, writing the multiplicand",
		Word: 0x65e0e000, Form: ExtFormMulAcc, PgQual: ExtQualMerging, Arr: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FNMSB as ZFNMSB; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFMLA", Summary: "Fused floating-point multiply-add, writing the addend",
		Word: 0x65600000, Form: ExtFormMulAcc, PgQual: ExtQualMerging, Arr: ExtArrH, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FMLA (vectors) as ZFMLA; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFMLA", Summary: "Fused floating-point multiply-add, writing the addend",
		Word: 0x65a00000, Form: ExtFormMulAcc, PgQual: ExtQualMerging, Arr: ExtArrS, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FMLA (vectors) as ZFMLA; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFMLA", Summary: "Fused floating-point multiply-add, writing the addend",
		Word: 0x65e00000, Form: ExtFormMulAcc, PgQual: ExtQualMerging, Arr: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FMLA (vectors) as ZFMLA; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFMLS", Summary: "Fused floating-point multiply-subtract, writing the addend",
		Word: 0x65602000, Form: ExtFormMulAcc, PgQual: ExtQualMerging, Arr: ExtArrH, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FMLS (vectors) as ZFMLS; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFMLS", Summary: "Fused floating-point multiply-subtract, writing the addend",
		Word: 0x65a02000, Form: ExtFormMulAcc, PgQual: ExtQualMerging, Arr: ExtArrS, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FMLS (vectors) as ZFMLS; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFMLS", Summary: "Fused floating-point multiply-subtract, writing the addend",
		Word: 0x65e02000, Form: ExtFormMulAcc, PgQual: ExtQualMerging, Arr: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FMLS (vectors) as ZFMLS; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFNMLA", Summary: "Fused negated floating-point multiply-add, writing the addend",
		Word: 0x65604000, Form: ExtFormMulAcc, PgQual: ExtQualMerging, Arr: ExtArrH, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FNMLA as ZFNMLA; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFNMLA", Summary: "Fused negated floating-point multiply-add, writing the addend",
		Word: 0x65a04000, Form: ExtFormMulAcc, PgQual: ExtQualMerging, Arr: ExtArrS, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FNMLA as ZFNMLA; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFNMLA", Summary: "Fused negated floating-point multiply-add, writing the addend",
		Word: 0x65e04000, Form: ExtFormMulAcc, PgQual: ExtQualMerging, Arr: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FNMLA as ZFNMLA; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFNMLS", Summary: "Fused negated floating-point multiply-subtract, writing the addend",
		Word: 0x65606000, Form: ExtFormMulAcc, PgQual: ExtQualMerging, Arr: ExtArrH, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FNMLS as ZFNMLS; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFNMLS", Summary: "Fused negated floating-point multiply-subtract, writing the addend",
		Word: 0x65a06000, Form: ExtFormMulAcc, PgQual: ExtQualMerging, Arr: ExtArrS, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FNMLS as ZFNMLS; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFNMLS", Summary: "Fused negated floating-point multiply-subtract, writing the addend",
		Word: 0x65e06000, Form: ExtFormMulAcc, PgQual: ExtQualMerging, Arr: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FNMLS as ZFNMLS; inst_gen.go + arm64sveenc.s"},

	// The unpredicated three-vector floating-point forms, Zm first in the
	// spelled order, one row per size.
	{Name: "ZFADD", Summary: "Floating-point add, unpredicated",
		Word: 0x65400000, Form: ExtFormVectorsZm, Arr: ExtArrH, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FADD (vectors, unpredicated) as ZFADD; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFADD", Summary: "Floating-point add, unpredicated",
		Word: 0x65800000, Form: ExtFormVectorsZm, Arr: ExtArrS, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FADD (vectors, unpredicated) as ZFADD; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFADD", Summary: "Floating-point add, unpredicated",
		Word: 0x65c00000, Form: ExtFormVectorsZm, Arr: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FADD (vectors, unpredicated) as ZFADD; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFSUB", Summary: "Floating-point subtract, unpredicated",
		Word: 0x65400400, Form: ExtFormVectorsZm, Arr: ExtArrH, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FSUB (vectors, unpredicated) as ZFSUB; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFSUB", Summary: "Floating-point subtract, unpredicated",
		Word: 0x65800400, Form: ExtFormVectorsZm, Arr: ExtArrS, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FSUB (vectors, unpredicated) as ZFSUB; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFSUB", Summary: "Floating-point subtract, unpredicated",
		Word: 0x65c00400, Form: ExtFormVectorsZm, Arr: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FSUB (vectors, unpredicated) as ZFSUB; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFMUL", Summary: "Floating-point multiply, unpredicated",
		Word: 0x65400800, Form: ExtFormVectorsZm, Arr: ExtArrH, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FMUL (vectors, unpredicated) as ZFMUL; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFMUL", Summary: "Floating-point multiply, unpredicated",
		Word: 0x65800800, Form: ExtFormVectorsZm, Arr: ExtArrS, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FMUL (vectors, unpredicated) as ZFMUL; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFMUL", Summary: "Floating-point multiply, unpredicated",
		Word: 0x65c00800, Form: ExtFormVectorsZm, Arr: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FMUL (vectors, unpredicated) as ZFMUL; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFRECPS", Summary: "Floating-point reciprocal step",
		Word: 0x65401800, Form: ExtFormVectorsZm, Arr: ExtArrH, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FRECPS as ZFRECPS; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFRECPS", Summary: "Floating-point reciprocal step",
		Word: 0x65801800, Form: ExtFormVectorsZm, Arr: ExtArrS, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FRECPS as ZFRECPS; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFRECPS", Summary: "Floating-point reciprocal step",
		Word: 0x65c01800, Form: ExtFormVectorsZm, Arr: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FRECPS as ZFRECPS; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFRSQRTS", Summary: "Floating-point reciprocal square-root step",
		Word: 0x65401c00, Form: ExtFormVectorsZm, Arr: ExtArrH, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FRSQRTS as ZFRSQRTS; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFRSQRTS", Summary: "Floating-point reciprocal square-root step",
		Word: 0x65801c00, Form: ExtFormVectorsZm, Arr: ExtArrS, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FRSQRTS as ZFRSQRTS; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFRSQRTS", Summary: "Floating-point reciprocal square-root step",
		Word: 0x65c01c00, Form: ExtFormVectorsZm, Arr: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FRSQRTS as ZFRSQRTS; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFTSMUL", Summary: "Floating-point trigonometric starting value multiply",
		Word: 0x65400c00, Form: ExtFormVectorsZm, Arr: ExtArrH, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FTSMUL as ZFTSMUL; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFTSMUL", Summary: "Floating-point trigonometric starting value multiply",
		Word: 0x65800c00, Form: ExtFormVectorsZm, Arr: ExtArrS, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FTSMUL as ZFTSMUL; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFTSMUL", Summary: "Floating-point trigonometric starting value multiply",
		Word: 0x65c00c00, Form: ExtFormVectorsZm, Arr: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FTSMUL as ZFTSMUL; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFTSSEL", Summary: "Floating-point trigonometric select coefficient",
		Word: 0x0460b000, Form: ExtFormVectorsZm, Arr: ExtArrH, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FTSSEL as ZFTSSEL; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFTSSEL", Summary: "Floating-point trigonometric select coefficient",
		Word: 0x04a0b000, Form: ExtFormVectorsZm, Arr: ExtArrS, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FTSSEL as ZFTSSEL; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFTSSEL", Summary: "Floating-point trigonometric select coefficient",
		Word: 0x04e0b000, Form: ExtFormVectorsZm, Arr: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FTSSEL as ZFTSSEL; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFCLAMP", Summary: "Floating-point clamp to the sources' range",
		Word: 0x64602400, Form: ExtFormVectorsZm, Arr: ExtArrH, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J SVE2.1: FCLAMP as ZFCLAMP; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFCLAMP", Summary: "Floating-point clamp to the sources' range",
		Word: 0x64a02400, Form: ExtFormVectorsZm, Arr: ExtArrS, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J SVE2.1: FCLAMP as ZFCLAMP; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFCLAMP", Summary: "Floating-point clamp to the sources' range",
		Word: 0x64e02400, Form: ExtFormVectorsZm, Arr: ExtArrD, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J SVE2.1: FCLAMP as ZFCLAMP; inst_gen.go + arm64sveenc.s"},

	// --- the SVE2.1 dual-register narrowing shifts ----------------------------
	//
	// The two-source narrowing shifts whose sources spell one bracketed dash
	// list: the .S list over a .H destination is the size the corpus pins,
	// its selector bit part of the row's word.  The .H list over a .B
	// destination arrives below from the published binutils-gdb table and
	// Arm's interleaved page, the immediate layout quoted there rather than
	// guessed, and the unrounded members beside them quote the same page's
	// five-bit tsize::imm3 field.
	{Name: "ZSQRSHRN", Summary: "Saturating rounding signed shift right narrowing, dual registers",
		Word: 0x45b02800, Form: ExtFormShiftImmNarrowDual, Arr: ExtArrS, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J SVE2.1: SQRSHRN (dual-register); inst_gen.go + arm64sveenc.s"},
	{Name: "ZSQRSHRUN", Summary: "Saturating rounding unsigned shift right narrowing from signed, dual registers",
		Word: 0x45b00800, Form: ExtFormShiftImmNarrowDual, Arr: ExtArrS, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J SVE2.1: SQRSHRUN (dual-register); inst_gen.go + arm64sveenc.s"},
	{Name: "ZUQRSHRN", Summary: "Saturating rounding unsigned shift right narrowing, dual registers",
		Word: 0x45b03800, Form: ExtFormShiftImmNarrowDual, Arr: ExtArrS, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J SVE2.1: UQRSHRN (dual-register); inst_gen.go + arm64sveenc.s"},

	// The SVE2.3 half of the dual family: the .B destination over an .H list,
	// the amount 1..8 riding the three-bit slot with the class marker at bit
	// 19, DDI 111108 2026-09 "to interleaved integer" 8-bit variant
	// (shift = esize - UInt(imm3)), the binutils-gdb 2.46.1 table laying
	// the trio at 0x45a82800, 0x45a80800 and 0x45a83800 under
	// FEAT_SVE2p3 || FEAT_SME2p3.  The unrounded SVE_SHRIMM_UNPRED_22 trio
	// beside them (0x45a00000, 0x45a02000, 0x45a01000) is wired below on
	// the published page's quote: DDI 111108 (2026-09), "SQSHRN: Signed
	// saturating shift right narrow by immediate to interleaved integer",
	// lays the amount as shift = (2 x esize) - UInt(tsize::imm3) over the
	// five bits at 20..16, the range one to the number of bits per
	// destination element and tsize '00' reserved, so the .B destination
	// keeps tsize '01' (the bit-19 marker, imm3 at 18..16) and the .H
	// destination takes tsize '1x' (bit 20, imm4 at 19..16).  The
	// binutils table carries both sizes in one row through its BH/HS
	// qualifier; the layer splits them the way it splits every size, one
	// row per list arrangement.
	{Name: "ZSQRSHRN", Summary: "Saturating rounding signed shift right narrowing, dual registers, .H sources to .B",
		Word: 0x45a82800, Form: ExtFormShiftImmNarrowDual, Arr: ExtArrH, Feature: ExtFeatureSVE2p3,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: SQRSHRN (dual-register); binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p3_SME2p3_INSN sqrshrn, SME_SHRIMM3"},
	{Name: "ZSQRSHRUN", Summary: "Saturating rounding unsigned shift right narrowing from signed, dual registers, .H sources to .B",
		Word: 0x45a80800, Form: ExtFormShiftImmNarrowDual, Arr: ExtArrH, Feature: ExtFeatureSVE2p3,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: SQRSHRUN (dual-register); binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p3_SME2p3_INSN sqrshrun, SME_SHRIMM3"},
	{Name: "ZUQRSHRN", Summary: "Saturating rounding unsigned shift right narrowing, dual registers, .H sources to .B",
		Word: 0x45a83800, Form: ExtFormShiftImmNarrowDual, Arr: ExtArrH, Feature: ExtFeatureSVE2p3,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: UQRSHRN (dual-register); binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p3_SME2p3_INSN uqrshrn, SME_SHRIMM3"},
	{Name: "ZSQSHRN", Summary: "Saturating signed shift right narrowing, dual registers, unrounded, .S sources to .H",
		Word: 0x45b00000, Form: ExtFormShiftImmNarrowDual, Arr: ExtArrS, Feature: ExtFeatureSVE2p3,
		Ref: "ARM DDI 111108 (2026-09): SQSHRN (by immediate, to interleaved integer), shift = (2 x esize) - UInt(tsize:imm3), tsize '00' reserved; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p3_SME2p3_INSN sqshrn, SVE_SHRIMM_UNPRED_22"},
	{Name: "ZSQSHRN", Summary: "Saturating signed shift right narrowing, dual registers, unrounded, .H sources to .B",
		Word: 0x45a80000, Form: ExtFormShiftImmNarrowDual, Arr: ExtArrH, Feature: ExtFeatureSVE2p3,
		Ref: "ARM DDI 111108 (2026-09): SQSHRN (by immediate, to interleaved integer), shift = (2 x esize) - UInt(tsize:imm3), tsize '00' reserved; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p3_SME2p3_INSN sqshrn, SVE_SHRIMM_UNPRED_22"},
	{Name: "ZSQSHRUN", Summary: "Saturating unsigned shift right narrowing from signed, dual registers, unrounded, .S sources to .H",
		Word: 0x45b02000, Form: ExtFormShiftImmNarrowDual, Arr: ExtArrS, Feature: ExtFeatureSVE2p3,
		Ref: "ARM DDI 111108 (2026-09): SQSHRUN (by immediate, to interleaved unsigned integer), shift = (2 x esize) - UInt(tsize:imm3), tsize '00' reserved; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p3_SME2p3_INSN sqshrun, SVE_SHRIMM_UNPRED_22"},
	{Name: "ZSQSHRUN", Summary: "Saturating unsigned shift right narrowing from signed, dual registers, unrounded, .H sources to .B",
		Word: 0x45a82000, Form: ExtFormShiftImmNarrowDual, Arr: ExtArrH, Feature: ExtFeatureSVE2p3,
		Ref: "ARM DDI 111108 (2026-09): SQSHRUN (by immediate, to interleaved unsigned integer), shift = (2 x esize) - UInt(tsize:imm3), tsize '00' reserved; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p3_SME2p3_INSN sqshrun, SVE_SHRIMM_UNPRED_22"},
	{Name: "ZUQSHRN", Summary: "Saturating unsigned shift right narrowing, dual registers, unrounded, .S sources to .H",
		Word: 0x45b01000, Form: ExtFormShiftImmNarrowDual, Arr: ExtArrS, Feature: ExtFeatureSVE2p3,
		Ref: "ARM DDI 111108 (2026-09): UQSHRN (by immediate, to interleaved integer), shift = (2 x esize) - UInt(tsize:imm3), tsize '00' reserved; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p3_SME2p3_INSN uqshrn, SVE_SHRIMM_UNPRED_22"},
	{Name: "ZUQSHRN", Summary: "Saturating unsigned shift right narrowing, dual registers, unrounded, .H sources to .B",
		Word: 0x45a81000, Form: ExtFormShiftImmNarrowDual, Arr: ExtArrH, Feature: ExtFeatureSVE2p3,
		Ref: "ARM DDI 111108 (2026-09): UQSHRN (by immediate, to interleaved integer), shift = (2 x esize) - UInt(tsize:imm3), tsize '00' reserved; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p3_SME2p3_INSN uqshrn, SVE_SHRIMM_UNPRED_22"},
	// --- the SVE2 non-temporal loads and stores --------------------------------
	//
	// The non-temporal family moves one vector between memory and the
	// register file without the cache hierarchy's usual residency hints:
	// the pair mode addresses through two general registers, the
	// vector-base mode through a general offset on a .S or .D vector of
	// per-lane bases, and the scalar mode through a signed imm4 multiple of
	// the vector length.  The rows below carry the addressing mode as
	// metadata exactly like the gathers above, and the golden test pins
	// every corpus line byte for byte.

	{Name: "ZLDNT1B", Summary: "Load one vector of bytes, non-temporal, two general registers",
		Word: 0xa400c000, Form: ExtFormSveLoad, SveMode: ExtMemPair, SveShift: 0, Arr: ExtArrB, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: LDNT1B (non-temporal, scalar plus register) as ZLDNT1B; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN ldnt1b"},
	{Name: "ZLDNT1B", Summary: "Load one vector of bytes, non-temporal, general offset on .S bases",
		Word: 0x8400a000, Form: ExtFormSveLoad, SveMode: ExtMemGenVecOff, SveShift: 0, SveBase: ExtArrS, Arr: ExtArrS, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: LDNT1B (scalar plus vector); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLDNT1B", Summary: "Load one vector of bytes, non-temporal, general offset on .D bases",
		Word: 0xc400c000, Form: ExtFormSveLoad, SveMode: ExtMemGenVecOff, SveShift: 0, SveBase: ExtArrD, Arr: ExtArrD, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: LDNT1B (scalar plus vector); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLDNT1B", Summary: "Load one vector of bytes, non-temporal, scalar base with imm4 times VL",
		Word: 0xa400e000, Form: ExtFormSveLoad, SveMode: ExtMemScalVL, SveShift: 0, Arr: ExtArrB, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: LDNT1B (non-temporal, scalar plus immediate (MUL VL)) as ZLDNT1B; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN ldnt1b"},
	{Name: "ZLDNT1H", Summary: "Load one vector of halfwords, non-temporal, two general registers",
		Word: 0xa480c000, Form: ExtFormSveLoad, SveMode: ExtMemPair, SveShift: 1, Arr: ExtArrH, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: LDNT1H (non-temporal, scalar plus register, scaled) as ZLDNT1H; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN ldnt1h"},
	{Name: "ZLDNT1H", Summary: "Load one vector of halfwords, non-temporal, general offset on .S bases",
		Word: 0x8480a000, Form: ExtFormSveLoad, SveMode: ExtMemGenVecOff, SveShift: 0, SveBase: ExtArrS, Arr: ExtArrS, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: LDNT1H (scalar plus vector); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLDNT1H", Summary: "Load one vector of halfwords, non-temporal, general offset on .D bases",
		Word: 0xc480c000, Form: ExtFormSveLoad, SveMode: ExtMemGenVecOff, SveShift: 0, SveBase: ExtArrD, Arr: ExtArrD, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: LDNT1H (scalar plus vector); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLDNT1H", Summary: "Load one vector of halfwords, non-temporal, scalar base with imm4 times VL",
		Word: 0xa480e000, Form: ExtFormSveLoad, SveMode: ExtMemScalVL, SveShift: 0, Arr: ExtArrH, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: LDNT1H (non-temporal, scalar plus immediate (MUL VL)) as ZLDNT1H; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN ldnt1h"},
	{Name: "ZLDNT1W", Summary: "Load one vector of words, non-temporal, two general registers",
		Word: 0xa500c000, Form: ExtFormSveLoad, SveMode: ExtMemPair, SveShift: 2, Arr: ExtArrS, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: LDNT1W (non-temporal, scalar plus register, scaled) as ZLDNT1W; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN ldnt1w"},
	{Name: "ZLDNT1W", Summary: "Load one vector of words, non-temporal, general offset on .S bases",
		Word: 0x8500a000, Form: ExtFormSveLoad, SveMode: ExtMemGenVecOff, SveShift: 0, SveBase: ExtArrS, Arr: ExtArrS, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: LDNT1W (scalar plus vector); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLDNT1W", Summary: "Load one vector of words, non-temporal, general offset on .D bases",
		Word: 0xc500c000, Form: ExtFormSveLoad, SveMode: ExtMemGenVecOff, SveShift: 0, SveBase: ExtArrD, Arr: ExtArrD, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: LDNT1W (scalar plus vector); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLDNT1W", Summary: "Load one vector of words, non-temporal, scalar base with imm4 times VL",
		Word: 0xa500e000, Form: ExtFormSveLoad, SveMode: ExtMemScalVL, SveShift: 0, Arr: ExtArrS, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: LDNT1W (non-temporal, scalar plus immediate (MUL VL)) as ZLDNT1W; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN ldnt1w"},
	{Name: "ZLDNT1D", Summary: "Load one vector of doublewords, non-temporal, two general registers",
		Word: 0xa580c000, Form: ExtFormSveLoad, SveMode: ExtMemPair, SveShift: 3, Arr: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: LDNT1D (non-temporal, scalar plus register, scaled) as ZLDNT1D; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN ldnt1d"},
	{Name: "ZLDNT1D", Summary: "Load one vector of doublewords, non-temporal, general offset on .D bases",
		Word: 0xc580c000, Form: ExtFormSveLoad, SveMode: ExtMemGenVecOff, SveShift: 0, SveBase: ExtArrD, Arr: ExtArrD, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: LDNT1D (scalar plus vector); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLDNT1D", Summary: "Load one vector of doublewords, non-temporal, scalar base with imm4 times VL",
		Word: 0xa580e000, Form: ExtFormSveLoad, SveMode: ExtMemScalVL, SveShift: 0, Arr: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: LDNT1D (non-temporal, scalar plus immediate (MUL VL)) as ZLDNT1D; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN ldnt1d"},
	{Name: "ZLDNT1SB", Summary: "Load one vector of sign-extended bytes, non-temporal, general offset on .S bases",
		Word: 0x84008000, Form: ExtFormSveLoad, SveMode: ExtMemGenVecOff, SveShift: 0, SveBase: ExtArrS, Arr: ExtArrS, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: LDNT1SB (scalar plus vector); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLDNT1SB", Summary: "Load one vector of sign-extended bytes, non-temporal, general offset on .D bases",
		Word: 0xc4008000, Form: ExtFormSveLoad, SveMode: ExtMemGenVecOff, SveShift: 0, SveBase: ExtArrD, Arr: ExtArrD, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: LDNT1SB (scalar plus vector); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLDNT1SH", Summary: "Load one vector of sign-extended halfwords, non-temporal, general offset on .S bases",
		Word: 0x84808000, Form: ExtFormSveLoad, SveMode: ExtMemGenVecOff, SveShift: 0, SveBase: ExtArrS, Arr: ExtArrS, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: LDNT1SH (scalar plus vector); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLDNT1SH", Summary: "Load one vector of sign-extended halfwords, non-temporal, general offset on .D bases",
		Word: 0xc4808000, Form: ExtFormSveLoad, SveMode: ExtMemGenVecOff, SveShift: 0, SveBase: ExtArrD, Arr: ExtArrD, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: LDNT1SH (scalar plus vector); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLDNT1SW", Summary: "Load one vector of sign-extended words, non-temporal, general offset on .D bases",
		Word: 0xc5008000, Form: ExtFormSveLoad, SveMode: ExtMemGenVecOff, SveShift: 0, SveBase: ExtArrD, Arr: ExtArrD, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: LDNT1SW (scalar plus vector); inst_gen.go + arm64sveenc.s"},

	{Name: "ZSTNT1B", Summary: "Store one vector of bytes, non-temporal, two general registers",
		Word: 0xe4006000, Form: ExtFormSveStore, SveMode: ExtMemPair, SveShift: 0, Arr: ExtArrB, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: STNT1B (non-temporal, scalar plus register) as ZSTNT1B; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN stnt1b"},
	{Name: "ZSTNT1B", Summary: "Store one vector of bytes, non-temporal, general offset on .S bases",
		Word: 0xe4402000, Form: ExtFormSveStore, SveMode: ExtMemGenVecOff, SveShift: 0, SveBase: ExtArrS, Arr: ExtArrS, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: STNT1B (scalar plus vector); inst_gen.go + arm64sveenc.s"},
	{Name: "ZSTNT1B", Summary: "Store one vector of bytes, non-temporal, general offset on .D bases",
		Word: 0xe4002000, Form: ExtFormSveStore, SveMode: ExtMemGenVecOff, SveShift: 0, SveBase: ExtArrD, Arr: ExtArrD, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: STNT1B (scalar plus vector); inst_gen.go + arm64sveenc.s"},
	{Name: "ZSTNT1B", Summary: "Store one vector of bytes, non-temporal, scalar base with imm4 times VL",
		Word: 0xe410e000, Form: ExtFormSveStore, SveMode: ExtMemScalVL, SveShift: 0, Arr: ExtArrB, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: STNT1B (non-temporal, scalar plus immediate (MUL VL)) as ZSTNT1B; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN stnt1b"},
	{Name: "ZSTNT1H", Summary: "Store one vector of halfwords, non-temporal, two general registers",
		Word: 0xe4806000, Form: ExtFormSveStore, SveMode: ExtMemPair, SveShift: 1, Arr: ExtArrH, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: STNT1H (non-temporal, scalar plus register, scaled) as ZSTNT1H; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN stnt1h"},
	{Name: "ZSTNT1H", Summary: "Store one vector of halfwords, non-temporal, general offset on .S bases",
		Word: 0xe4c02000, Form: ExtFormSveStore, SveMode: ExtMemGenVecOff, SveShift: 0, SveBase: ExtArrS, Arr: ExtArrS, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: STNT1H (scalar plus vector); inst_gen.go + arm64sveenc.s"},
	{Name: "ZSTNT1H", Summary: "Store one vector of halfwords, non-temporal, general offset on .D bases",
		Word: 0xe4802000, Form: ExtFormSveStore, SveMode: ExtMemGenVecOff, SveShift: 0, SveBase: ExtArrD, Arr: ExtArrD, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: STNT1H (scalar plus vector); inst_gen.go + arm64sveenc.s"},
	{Name: "ZSTNT1H", Summary: "Store one vector of halfwords, non-temporal, scalar base with imm4 times VL",
		Word: 0xe490e000, Form: ExtFormSveStore, SveMode: ExtMemScalVL, SveShift: 0, Arr: ExtArrH, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: STNT1H (non-temporal, scalar plus immediate (MUL VL)) as ZSTNT1H; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN stnt1h"},
	{Name: "ZSTNT1W", Summary: "Store one vector of words, non-temporal, two general registers",
		Word: 0xe5006000, Form: ExtFormSveStore, SveMode: ExtMemPair, SveShift: 2, Arr: ExtArrS, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: STNT1W (non-temporal, scalar plus register, scaled) as ZSTNT1W; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN stnt1w"},
	{Name: "ZSTNT1W", Summary: "Store one vector of words, non-temporal, general offset on .S bases",
		Word: 0xe5402000, Form: ExtFormSveStore, SveMode: ExtMemGenVecOff, SveShift: 0, SveBase: ExtArrS, Arr: ExtArrS, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: STNT1W (scalar plus vector); inst_gen.go + arm64sveenc.s"},
	{Name: "ZSTNT1W", Summary: "Store one vector of words, non-temporal, general offset on .D bases",
		Word: 0xe5002000, Form: ExtFormSveStore, SveMode: ExtMemGenVecOff, SveShift: 0, SveBase: ExtArrD, Arr: ExtArrD, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: STNT1W (scalar plus vector); inst_gen.go + arm64sveenc.s"},
	{Name: "ZSTNT1W", Summary: "Store one vector of words, non-temporal, scalar base with imm4 times VL",
		Word: 0xe510e000, Form: ExtFormSveStore, SveMode: ExtMemScalVL, SveShift: 0, Arr: ExtArrS, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: STNT1W (non-temporal, scalar plus immediate (MUL VL)) as ZSTNT1W; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN stnt1w"},
	{Name: "ZSTNT1D", Summary: "Store one vector of doublewords, non-temporal, two general registers",
		Word: 0xe5806000, Form: ExtFormSveStore, SveMode: ExtMemPair, SveShift: 3, Arr: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: STNT1D (non-temporal, scalar plus register, scaled) as ZSTNT1D; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN stnt1d"},
	{Name: "ZSTNT1D", Summary: "Store one vector of doublewords, non-temporal, general offset on .D bases",
		Word: 0xe5802000, Form: ExtFormSveStore, SveMode: ExtMemGenVecOff, SveShift: 0, SveBase: ExtArrD, Arr: ExtArrD, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: STNT1D (scalar plus vector); inst_gen.go + arm64sveenc.s"},
	{Name: "ZSTNT1D", Summary: "Store one vector of doublewords, non-temporal, scalar base with imm4 times VL",
		Word: 0xe590e000, Form: ExtFormSveStore, SveMode: ExtMemScalVL, SveShift: 0, Arr: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: STNT1D (non-temporal, scalar plus immediate (MUL VL)) as ZSTNT1D; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN stnt1d"},

	// The SME2 multi-vector non-temporal loads and stores: a
	// predicate-as-counter governs and the range list names two or four
	// consecutive registers; the VL-scaled rows divide the multiplier by
	// the list length, which the row's SveShift names as its log2.

	{Name: "ZLDNT1B", Summary: "Load two vectors of bytes, non-temporal, under a predicate-as-counter",
		Word: 0xa0000001, Form: ExtFormSveLoadMulti, SveMode: ExtMemPair, SveShift: 0, Arr: ExtArrB, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: LDNT1B (non-temporal, scalar plus register index, 2 consecutive registers) as ZLDNT1B; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p1_SME2_INSN ldnt1b"},
	{Name: "ZLDNT1B", Summary: "Load four vectors of bytes, non-temporal, under a predicate-as-counter",
		Word: 0xa0008001, Form: ExtFormSveLoadMulti, SveMode: ExtMemPair, SveShift: 0, Arr: ExtArrB, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: LDNT1B (non-temporal, scalar plus register index, 4 consecutive registers) as ZLDNT1B; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p1_SME2_INSN ldnt1b"},
	{Name: "ZLDNT1B", Summary: "Load two vectors of bytes, non-temporal, scalar base, list-scaled imm4 times VL",
		Word: 0xa0400001, Form: ExtFormSveLoadMulti, SveMode: ExtMemScalVLMulti, SveShift: 1, Arr: ExtArrB, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: LDNT1B (non-temporal, scalar plus immediate, consecutive registers) as ZLDNT1B; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p1_SME2_INSN ldnt1b"},
	{Name: "ZLDNT1B", Summary: "Load four vectors of bytes, non-temporal, scalar base, list-scaled imm4 times VL",
		Word: 0xa0408001, Form: ExtFormSveLoadMulti, SveMode: ExtMemScalVLMulti, SveShift: 2, Arr: ExtArrB, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: LDNT1B (non-temporal, scalar plus immediate, consecutive registers) as ZLDNT1B; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p1_SME2_INSN ldnt1b"},
	{Name: "ZLDNT1H", Summary: "Load two vectors of halfwords, non-temporal, under a predicate-as-counter",
		Word: 0xa0002001, Form: ExtFormSveLoadMulti, SveMode: ExtMemPair, SveShift: 1, Arr: ExtArrH, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: LDNT1H (non-temporal, scalar plus register index, 2 consecutive registers) as ZLDNT1H; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p1_SME2_INSN ldnt1h"},
	{Name: "ZLDNT1H", Summary: "Load four vectors of halfwords, non-temporal, under a predicate-as-counter",
		Word: 0xa000a001, Form: ExtFormSveLoadMulti, SveMode: ExtMemPair, SveShift: 1, Arr: ExtArrH, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: LDNT1H (non-temporal, scalar plus register index, 4 consecutive registers) as ZLDNT1H; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p1_SME2_INSN ldnt1h"},
	{Name: "ZLDNT1H", Summary: "Load two vectors of halfwords, non-temporal, scalar base, list-scaled imm4 times VL",
		Word: 0xa0402001, Form: ExtFormSveLoadMulti, SveMode: ExtMemScalVLMulti, SveShift: 1, Arr: ExtArrH, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: LDNT1H (non-temporal, scalar plus immediate, consecutive registers) as ZLDNT1H; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p1_SME2_INSN ldnt1h"},
	{Name: "ZLDNT1H", Summary: "Load four vectors of halfwords, non-temporal, scalar base, list-scaled imm4 times VL",
		Word: 0xa040a001, Form: ExtFormSveLoadMulti, SveMode: ExtMemScalVLMulti, SveShift: 2, Arr: ExtArrH, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: LDNT1H (non-temporal, scalar plus immediate, consecutive registers) as ZLDNT1H; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p1_SME2_INSN ldnt1h"},
	{Name: "ZLDNT1W", Summary: "Load two vectors of words, non-temporal, under a predicate-as-counter",
		Word: 0xa0004001, Form: ExtFormSveLoadMulti, SveMode: ExtMemPair, SveShift: 2, Arr: ExtArrS, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: LDNT1W (non-temporal, scalar plus register index, 2 consecutive registers) as ZLDNT1W; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p1_SME2_INSN ldnt1w"},
	{Name: "ZLDNT1W", Summary: "Load four vectors of words, non-temporal, under a predicate-as-counter",
		Word: 0xa000c001, Form: ExtFormSveLoadMulti, SveMode: ExtMemPair, SveShift: 2, Arr: ExtArrS, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: LDNT1W (non-temporal, scalar plus register index, 4 consecutive registers) as ZLDNT1W; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p1_SME2_INSN ldnt1w"},
	{Name: "ZLDNT1W", Summary: "Load two vectors of words, non-temporal, scalar base, list-scaled imm4 times VL",
		Word: 0xa0404001, Form: ExtFormSveLoadMulti, SveMode: ExtMemScalVLMulti, SveShift: 1, Arr: ExtArrS, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: LDNT1W (non-temporal, scalar plus immediate, consecutive registers) as ZLDNT1W; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p1_SME2_INSN ldnt1w"},
	{Name: "ZLDNT1W", Summary: "Load four vectors of words, non-temporal, scalar base, list-scaled imm4 times VL",
		Word: 0xa040c001, Form: ExtFormSveLoadMulti, SveMode: ExtMemScalVLMulti, SveShift: 2, Arr: ExtArrS, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: LDNT1W (non-temporal, scalar plus immediate, consecutive registers) as ZLDNT1W; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p1_SME2_INSN ldnt1w"},
	{Name: "ZLDNT1D", Summary: "Load two vectors of doublewords, non-temporal, under a predicate-as-counter",
		Word: 0xa0006001, Form: ExtFormSveLoadMulti, SveMode: ExtMemPair, SveShift: 3, Arr: ExtArrD, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: LDNT1D (non-temporal, scalar plus register index, 2 consecutive registers) as ZLDNT1D; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p1_SME2_INSN ldnt1d"},
	{Name: "ZLDNT1D", Summary: "Load four vectors of doublewords, non-temporal, under a predicate-as-counter",
		Word: 0xa000e001, Form: ExtFormSveLoadMulti, SveMode: ExtMemPair, SveShift: 3, Arr: ExtArrD, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: LDNT1D (non-temporal, scalar plus register index, 4 consecutive registers) as ZLDNT1D; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p1_SME2_INSN ldnt1d"},
	{Name: "ZLDNT1D", Summary: "Load two vectors of doublewords, non-temporal, scalar base, list-scaled imm4 times VL",
		Word: 0xa0406001, Form: ExtFormSveLoadMulti, SveMode: ExtMemScalVLMulti, SveShift: 1, Arr: ExtArrD, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: LDNT1D (non-temporal, scalar plus immediate, consecutive registers) as ZLDNT1D; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p1_SME2_INSN ldnt1d"},
	{Name: "ZLDNT1D", Summary: "Load four vectors of doublewords, non-temporal, scalar base, list-scaled imm4 times VL",
		Word: 0xa040e001, Form: ExtFormSveLoadMulti, SveMode: ExtMemScalVLMulti, SveShift: 2, Arr: ExtArrD, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: LDNT1D (non-temporal, scalar plus immediate, consecutive registers) as ZLDNT1D; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p1_SME2_INSN ldnt1d"},

	{Name: "ZSTNT1B", Summary: "Store two vectors of bytes, non-temporal, under a predicate-as-counter",
		Word: 0xa0200001, Form: ExtFormSveStoreMulti, SveMode: ExtMemPair, SveShift: 0, Arr: ExtArrB, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: STNT1B (non-temporal, scalar plus register index, 2 consecutive registers) as ZSTNT1B; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p1_SME2_INSN stnt1b"},
	{Name: "ZSTNT1B", Summary: "Store four vectors of bytes, non-temporal, under a predicate-as-counter",
		Word: 0xa0208001, Form: ExtFormSveStoreMulti, SveMode: ExtMemPair, SveShift: 0, Arr: ExtArrB, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: STNT1B (non-temporal, scalar plus register index, 4 consecutive registers) as ZSTNT1B; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p1_SME2_INSN stnt1b"},
	{Name: "ZSTNT1B", Summary: "Store two vectors of bytes, non-temporal, scalar base, list-scaled imm4 times VL",
		Word: 0xa0600001, Form: ExtFormSveStoreMulti, SveMode: ExtMemScalVLMulti, SveShift: 1, Arr: ExtArrB, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: STNT1B (non-temporal, scalar plus immediate, consecutive registers) as ZSTNT1B; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p1_SME2_INSN stnt1b"},
	{Name: "ZSTNT1B", Summary: "Store four vectors of bytes, non-temporal, scalar base, list-scaled imm4 times VL",
		Word: 0xa0608001, Form: ExtFormSveStoreMulti, SveMode: ExtMemScalVLMulti, SveShift: 2, Arr: ExtArrB, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: STNT1B (non-temporal, scalar plus immediate, consecutive registers) as ZSTNT1B; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p1_SME2_INSN stnt1b"},
	{Name: "ZSTNT1H", Summary: "Store two vectors of halfwords, non-temporal, under a predicate-as-counter",
		Word: 0xa0202001, Form: ExtFormSveStoreMulti, SveMode: ExtMemPair, SveShift: 1, Arr: ExtArrH, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: STNT1H (non-temporal, scalar plus register index, 2 consecutive registers) as ZSTNT1H; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p1_SME2_INSN stnt1h"},
	{Name: "ZSTNT1H", Summary: "Store four vectors of halfwords, non-temporal, under a predicate-as-counter",
		Word: 0xa020a001, Form: ExtFormSveStoreMulti, SveMode: ExtMemPair, SveShift: 1, Arr: ExtArrH, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: STNT1H (non-temporal, scalar plus register index, 4 consecutive registers) as ZSTNT1H; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p1_SME2_INSN stnt1h"},
	{Name: "ZSTNT1H", Summary: "Store two vectors of halfwords, non-temporal, scalar base, list-scaled imm4 times VL",
		Word: 0xa0602001, Form: ExtFormSveStoreMulti, SveMode: ExtMemScalVLMulti, SveShift: 1, Arr: ExtArrH, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: STNT1H (non-temporal, scalar plus immediate, consecutive registers) as ZSTNT1H; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p1_SME2_INSN stnt1h"},
	{Name: "ZSTNT1H", Summary: "Store four vectors of halfwords, non-temporal, scalar base, list-scaled imm4 times VL",
		Word: 0xa060a001, Form: ExtFormSveStoreMulti, SveMode: ExtMemScalVLMulti, SveShift: 2, Arr: ExtArrH, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: STNT1H (non-temporal, scalar plus immediate, consecutive registers) as ZSTNT1H; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p1_SME2_INSN stnt1h"},
	{Name: "ZSTNT1W", Summary: "Store two vectors of words, non-temporal, under a predicate-as-counter",
		Word: 0xa0204001, Form: ExtFormSveStoreMulti, SveMode: ExtMemPair, SveShift: 2, Arr: ExtArrS, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: STNT1W (non-temporal, scalar plus register index, 2 consecutive registers) as ZSTNT1W; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p1_SME2_INSN stnt1w"},
	{Name: "ZSTNT1W", Summary: "Store four vectors of words, non-temporal, under a predicate-as-counter",
		Word: 0xa020c001, Form: ExtFormSveStoreMulti, SveMode: ExtMemPair, SveShift: 2, Arr: ExtArrS, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: STNT1W (non-temporal, scalar plus register index, 4 consecutive registers) as ZSTNT1W; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p1_SME2_INSN stnt1w"},
	{Name: "ZSTNT1W", Summary: "Store two vectors of words, non-temporal, scalar base, list-scaled imm4 times VL",
		Word: 0xa0604001, Form: ExtFormSveStoreMulti, SveMode: ExtMemScalVLMulti, SveShift: 1, Arr: ExtArrS, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: STNT1W (non-temporal, scalar plus immediate, consecutive registers) as ZSTNT1W; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p1_SME2_INSN stnt1w"},
	{Name: "ZSTNT1W", Summary: "Store four vectors of words, non-temporal, scalar base, list-scaled imm4 times VL",
		Word: 0xa060c001, Form: ExtFormSveStoreMulti, SveMode: ExtMemScalVLMulti, SveShift: 2, Arr: ExtArrS, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: STNT1W (non-temporal, scalar plus immediate, consecutive registers) as ZSTNT1W; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p1_SME2_INSN stnt1w"},
	{Name: "ZSTNT1D", Summary: "Store two vectors of doublewords, non-temporal, under a predicate-as-counter",
		Word: 0xa0206001, Form: ExtFormSveStoreMulti, SveMode: ExtMemPair, SveShift: 3, Arr: ExtArrD, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: STNT1D (non-temporal, scalar plus register index, 2 consecutive registers) as ZSTNT1D; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p1_SME2_INSN stnt1d"},
	{Name: "ZSTNT1D", Summary: "Store four vectors of doublewords, non-temporal, under a predicate-as-counter",
		Word: 0xa020e001, Form: ExtFormSveStoreMulti, SveMode: ExtMemPair, SveShift: 3, Arr: ExtArrD, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: STNT1D (non-temporal, scalar plus register index, 4 consecutive registers) as ZSTNT1D; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p1_SME2_INSN stnt1d"},
	{Name: "ZSTNT1D", Summary: "Store two vectors of doublewords, non-temporal, scalar base, list-scaled imm4 times VL",
		Word: 0xa0606001, Form: ExtFormSveStoreMulti, SveMode: ExtMemScalVLMulti, SveShift: 1, Arr: ExtArrD, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: STNT1D (non-temporal, scalar plus immediate, consecutive registers) as ZSTNT1D; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p1_SME2_INSN stnt1d"},
	{Name: "ZSTNT1D", Summary: "Store four vectors of doublewords, non-temporal, scalar base, list-scaled imm4 times VL",
		Word: 0xa060e001, Form: ExtFormSveStoreMulti, SveMode: ExtMemScalVLMulti, SveShift: 2, Arr: ExtArrD, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: STNT1D (non-temporal, scalar plus immediate, consecutive registers) as ZSTNT1D; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p1_SME2_INSN stnt1d"},

	// --- the SVE2.1 broadcast loads ---------------------------------------------
	//
	// The LD1R family splats one element across the destination vector: the
	// plain and sign-extending members address a scalar base with an
	// immediate offset scaled by the access size, six unsigned imm6 bits at
	// 21..16 counting whole accesses (the toolchain's encodeImm61622V4 for
	// bytes, V1 halfwords, V2 words, V3 doublewords), and the other-prefetch
	// (LD1RO) and quad-prefetch (LD1RQ) members add the two-general-register
	// pair beside a scalar base whose immediate is a signed imm4 at 19..16;
	// the comments at each family name the scale it counts.

	{Name: "ZLD1RB", Summary: "Broadcast-load one byte, scalar base with scaled imm6",
		Word: 0x84408000, Form: ExtFormSveLoad, SveMode: ExtMemScalImm6, SveShift: 0, Arr: ExtArrB, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: LD1RB (scalar plus immediate); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD1RB", Summary: "Broadcast-load one byte into halfword lanes, scalar base with scaled imm6",
		Word: 0x8440a000, Form: ExtFormSveLoad, SveMode: ExtMemScalImm6, SveShift: 0, Arr: ExtArrH, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: LD1RB (scalar plus immediate); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD1RB", Summary: "Broadcast-load one byte into word lanes, scalar base with scaled imm6",
		Word: 0x8440c000, Form: ExtFormSveLoad, SveMode: ExtMemScalImm6, SveShift: 0, Arr: ExtArrS, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: LD1RB (scalar plus immediate); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD1RB", Summary: "Broadcast-load one byte into doubleword lanes, scalar base with scaled imm6",
		Word: 0x8440e000, Form: ExtFormSveLoad, SveMode: ExtMemScalImm6, SveShift: 0, Arr: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: LD1RB (scalar plus immediate); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD1RD", Summary: "Broadcast-load one doubleword, scalar base with scaled imm6",
		Word: 0x85c0e000, Form: ExtFormSveLoad, SveMode: ExtMemScalImm6, SveShift: 3, Arr: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: LD1RD (scalar plus immediate); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD1RH", Summary: "Broadcast-load one halfword, scalar base with scaled imm6",
		Word: 0x84c0a000, Form: ExtFormSveLoad, SveMode: ExtMemScalImm6, SveShift: 1, Arr: ExtArrH, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: LD1RH (scalar plus immediate); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD1RH", Summary: "Broadcast-load one halfword into word lanes, scalar base with scaled imm6",
		Word: 0x84c0c000, Form: ExtFormSveLoad, SveMode: ExtMemScalImm6, SveShift: 1, Arr: ExtArrS, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: LD1RH (scalar plus immediate); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD1RH", Summary: "Broadcast-load one halfword into doubleword lanes, scalar base with scaled imm6",
		Word: 0x84c0e000, Form: ExtFormSveLoad, SveMode: ExtMemScalImm6, SveShift: 1, Arr: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: LD1RH (scalar plus immediate); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD1RW", Summary: "Broadcast-load one word, scalar base with scaled imm6",
		Word: 0x8540c000, Form: ExtFormSveLoad, SveMode: ExtMemScalImm6, SveShift: 2, Arr: ExtArrS, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: LD1RW (scalar plus immediate); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD1RW", Summary: "Broadcast-load one word into doubleword lanes, scalar base with scaled imm6",
		Word: 0x8540e000, Form: ExtFormSveLoad, SveMode: ExtMemScalImm6, SveShift: 2, Arr: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: LD1RW (scalar plus immediate); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD1RSB", Summary: "Broadcast-load one sign-extended byte into halfword lanes, scalar base with scaled imm6",
		Word: 0x85c0c000, Form: ExtFormSveLoad, SveMode: ExtMemScalImm6, SveShift: 0, Arr: ExtArrH, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: LD1RSB (scalar plus immediate); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD1RSB", Summary: "Broadcast-load one sign-extended byte into word lanes, scalar base with scaled imm6",
		Word: 0x85c0a000, Form: ExtFormSveLoad, SveMode: ExtMemScalImm6, SveShift: 0, Arr: ExtArrS, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: LD1RSB (scalar plus immediate); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD1RSB", Summary: "Broadcast-load one sign-extended byte into doubleword lanes, scalar base with scaled imm6",
		Word: 0x85c08000, Form: ExtFormSveLoad, SveMode: ExtMemScalImm6, SveShift: 0, Arr: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: LD1RSB (scalar plus immediate); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD1RSH", Summary: "Broadcast-load one sign-extended halfword into word lanes, scalar base with scaled imm6",
		Word: 0x8540a000, Form: ExtFormSveLoad, SveMode: ExtMemScalImm6, SveShift: 1, Arr: ExtArrS, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: LD1RSH (scalar plus immediate); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD1RSH", Summary: "Broadcast-load one sign-extended halfword into doubleword lanes, scalar base with scaled imm6",
		Word: 0x85408000, Form: ExtFormSveLoad, SveMode: ExtMemScalImm6, SveShift: 1, Arr: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: LD1RSH (scalar plus immediate); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD1RSW", Summary: "Broadcast-load one sign-extended word into doubleword lanes, scalar base with scaled imm6",
		Word: 0x84c08000, Form: ExtFormSveLoad, SveMode: ExtMemScalImm6, SveShift: 2, Arr: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: LD1RSW (scalar plus immediate); inst_gen.go + arm64sveenc.s"},

	// The other-prefetch broadcasts' scalar immediate is a signed imm4 at
	// 19..16 counting whole 32-byte accesses (the toolchain's
	// encodeImm41620V2: "a multiple of 32 in the range -256 to 224"), bit 20
	// fixed zero, the same shape whatever element the row carries.
	{Name: "ZLD1ROB", Summary: "Broadcast-load one byte with the other prefetch hint, two general registers",
		Word: 0xa4200000, Form: ExtFormSveLoad, SveMode: ExtMemPair, SveShift: 0, Arr: ExtArrB, Feature: ExtFeatureF64MM,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: LD1ROB (scalar plus register), FEAT_F64MM as ZLD1ROB; binutils-gdb 2.46.1 aarch64-tbl.h: F64MATMUL_SVE_INSN ld1rob"},
	{Name: "ZLD1ROB", Summary: "Broadcast-load one byte with the other prefetch hint, scalar base",
		Word: 0xa4202000, Form: ExtFormSveLoad, SveMode: ExtMemScalImm4, SveShift: 5, Arr: ExtArrB, Feature: ExtFeatureF64MM,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: LD1ROB (scalar plus immediate), FEAT_F64MM as ZLD1ROB; binutils-gdb 2.46.1 aarch64-tbl.h: F64MATMUL_SVE_INSN ld1rob"},
	{Name: "ZLD1ROH", Summary: "Broadcast-load one halfword with the other prefetch hint, two general registers",
		Word: 0xa4a00000, Form: ExtFormSveLoad, SveMode: ExtMemPair, SveShift: 1, Arr: ExtArrH, Feature: ExtFeatureF64MM,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: LD1ROH (scalar plus register, scaled), FEAT_F64MM as ZLD1ROH; binutils-gdb 2.46.1 aarch64-tbl.h: F64MATMUL_SVE_INSN ld1roh"},
	{Name: "ZLD1ROH", Summary: "Broadcast-load one halfword with the other prefetch hint, scalar base",
		Word: 0xa4a02000, Form: ExtFormSveLoad, SveMode: ExtMemScalImm4, SveShift: 5, Arr: ExtArrH, Feature: ExtFeatureF64MM,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: LD1ROH (scalar plus immediate), FEAT_F64MM as ZLD1ROH; binutils-gdb 2.46.1 aarch64-tbl.h: F64MATMUL_SVE_INSN ld1roh"},
	{Name: "ZLD1ROW", Summary: "Broadcast-load one word with the other prefetch hint, two general registers",
		Word: 0xa5200000, Form: ExtFormSveLoad, SveMode: ExtMemPair, SveShift: 2, Arr: ExtArrS, Feature: ExtFeatureF64MM,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: LD1ROW (scalar plus register, scaled), FEAT_F64MM as ZLD1ROW; binutils-gdb 2.46.1 aarch64-tbl.h: F64MATMUL_SVE_INSN ld1row"},
	{Name: "ZLD1ROW", Summary: "Broadcast-load one word with the other prefetch hint, scalar base",
		Word: 0xa5202000, Form: ExtFormSveLoad, SveMode: ExtMemScalImm4, SveShift: 5, Arr: ExtArrS, Feature: ExtFeatureF64MM,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: LD1ROW (scalar plus immediate), FEAT_F64MM as ZLD1ROW; binutils-gdb 2.46.1 aarch64-tbl.h: F64MATMUL_SVE_INSN ld1row"},
	{Name: "ZLD1ROD", Summary: "Broadcast-load one doubleword with the other prefetch hint, two general registers",
		Word: 0xa5a00000, Form: ExtFormSveLoad, SveMode: ExtMemPair, SveShift: 3, Arr: ExtArrD, Feature: ExtFeatureF64MM,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: LD1ROD (scalar plus register, scaled), FEAT_F64MM as ZLD1ROD; binutils-gdb 2.46.1 aarch64-tbl.h: F64MATMUL_SVE_INSN ld1rod"},
	{Name: "ZLD1ROD", Summary: "Broadcast-load one doubleword with the other prefetch hint, scalar base",
		Word: 0xa5a02000, Form: ExtFormSveLoad, SveMode: ExtMemScalImm4, SveShift: 5, Arr: ExtArrD, Feature: ExtFeatureF64MM,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: LD1ROD (scalar plus immediate), FEAT_F64MM as ZLD1ROD; binutils-gdb 2.46.1 aarch64-tbl.h: F64MATMUL_SVE_INSN ld1rod"},
	// The quad-prefetch broadcasts' scalar immediate is a signed imm4 at
	// 19..16 counting whole 16-byte accesses (the toolchain's
	// encodeImm41620V1), bit 20 fixed zero, the same shape whatever element
	// the row carries.
	{Name: "ZLD1RQB", Summary: "Broadcast-load one byte with the quad prefetch hint, two general registers",
		Word: 0xa4000000, Form: ExtFormSveLoad, SveMode: ExtMemPair, SveShift: 0, Arr: ExtArrB, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: LD1RQB (scalar plus register) as ZLD1RQB; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN ld1rqb"},
	{Name: "ZLD1RQB", Summary: "Broadcast-load one byte with the quad prefetch hint, scalar base",
		Word: 0xa4002000, Form: ExtFormSveLoad, SveMode: ExtMemScalImm4, SveShift: 4, Arr: ExtArrB, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: LD1RQB (scalar plus immediate) as ZLD1RQB; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN ld1rqb"},
	{Name: "ZLD1RQH", Summary: "Broadcast-load one halfword with the quad prefetch hint, two general registers",
		Word: 0xa4800000, Form: ExtFormSveLoad, SveMode: ExtMemPair, SveShift: 1, Arr: ExtArrH, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: LD1RQH (scalar plus register, scaled) as ZLD1RQH; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN ld1rqh"},
	{Name: "ZLD1RQH", Summary: "Broadcast-load one halfword with the quad prefetch hint, scalar base",
		Word: 0xa4802000, Form: ExtFormSveLoad, SveMode: ExtMemScalImm4, SveShift: 4, Arr: ExtArrH, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: LD1RQH (scalar plus immediate) as ZLD1RQH; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN ld1rqh"},
	{Name: "ZLD1RQW", Summary: "Broadcast-load one word with the quad prefetch hint, two general registers",
		Word: 0xa5000000, Form: ExtFormSveLoad, SveMode: ExtMemPair, SveShift: 2, Arr: ExtArrS, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: LD1RQW (scalar plus register, scaled) as ZLD1RQW; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN ld1rqw"},
	{Name: "ZLD1RQW", Summary: "Broadcast-load one word with the quad prefetch hint, scalar base",
		Word: 0xa5002000, Form: ExtFormSveLoad, SveMode: ExtMemScalImm4, SveShift: 4, Arr: ExtArrS, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: LD1RQW (scalar plus immediate) as ZLD1RQW; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN ld1rqw"},
	{Name: "ZLD1RQD", Summary: "Broadcast-load one doubleword with the quad prefetch hint, two general registers",
		Word: 0xa5800000, Form: ExtFormSveLoad, SveMode: ExtMemPair, SveShift: 3, Arr: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: LD1RQD (scalar plus register, scaled) as ZLD1RQD; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN ld1rqd"},
	{Name: "ZLD1RQD", Summary: "Broadcast-load one doubleword with the quad prefetch hint, scalar base",
		Word: 0xa5802000, Form: ExtFormSveLoad, SveMode: ExtMemScalImm4, SveShift: 4, Arr: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: LD1RQD (scalar plus immediate) as ZLD1RQD; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN ld1rqd"},

	// --- the SVE prefetch classes -----------------------------------------------
	//
	// The prefetch family issues no data transfer: the governing predicate
	// selects the lanes whose addresses the operation hints at, the four-bit
	// prfop field carrying the named load and store, keep and stream hints
	// of the three cache levels.  The pair-prefetch class (PPRF) addresses
	// through two general registers or a scalar base with a signed imm6
	// multiple of the vector length, thirty-two counts either way (the
	// toolchain's encodeImm61622V5); the vector-prefetch class (ZPRF)
	// gathers through a modified vector of offsets or an immediate offset on
	// a vector of bases.

	{Name: "PPRFB", Summary: "Prefetch bytes by predicate, two general registers",
		Word: 0x8400c000, Form: ExtFormSvePrefetch, SveMode: ExtMemPair, SveShift: 0, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: PRFB (scalar plus scalar); inst_gen.go + arm64sveenc.s"},
	{Name: "PPRFH", Summary: "Prefetch halfwords by predicate, two general registers",
		Word: 0x8480c000, Form: ExtFormSvePrefetch, SveMode: ExtMemPair, SveShift: 1, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: PRFH (scalar plus scalar); inst_gen.go + arm64sveenc.s"},
	{Name: "PPRFW", Summary: "Prefetch words by predicate, two general registers",
		Word: 0x8500c000, Form: ExtFormSvePrefetch, SveMode: ExtMemPair, SveShift: 2, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: PRFW (scalar plus scalar); inst_gen.go + arm64sveenc.s"},
	{Name: "PPRFD", Summary: "Prefetch doublewords by predicate, two general registers",
		Word: 0x8580c000, Form: ExtFormSvePrefetch, SveMode: ExtMemPair, SveShift: 3, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: PRFD (scalar plus scalar); inst_gen.go + arm64sveenc.s"},
	{Name: "PPRFB", Summary: "Prefetch bytes by predicate, scalar base with imm6 times VL",
		Word: 0x85c00000, Form: ExtFormSvePrefetch, SveMode: ExtMemScalVL6, SveShift: 0, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: PRFB (scalar plus immediate); inst_gen.go + arm64sveenc.s"},
	{Name: "PPRFH", Summary: "Prefetch halfwords by predicate, scalar base with imm6 times VL",
		Word: 0x85c02000, Form: ExtFormSvePrefetch, SveMode: ExtMemScalVL6, SveShift: 0, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: PRFH (scalar plus immediate); inst_gen.go + arm64sveenc.s"},
	{Name: "PPRFW", Summary: "Prefetch words by predicate, scalar base with imm6 times VL",
		Word: 0x85c04000, Form: ExtFormSvePrefetch, SveMode: ExtMemScalVL6, SveShift: 0, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: PRFW (scalar plus immediate); inst_gen.go + arm64sveenc.s"},
	{Name: "PPRFD", Summary: "Prefetch doublewords by predicate, scalar base with imm6 times VL",
		Word: 0x85c06000, Form: ExtFormSvePrefetch, SveMode: ExtMemScalVL6, SveShift: 0, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: PRFD (scalar plus immediate); inst_gen.go + arm64sveenc.s"},

	{Name: "ZPRFB", Summary: "Prefetch bytes by predicate, .D vector offsets",
		Word: 0xc4608000, Form: ExtFormSvePrefetch, SveMode: ExtMemVecOff, SveShift: 0, SveBase: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: PRFB (vector, no modifier); inst_gen.go + arm64sveenc.s"},
	{Name: "ZPRFH", Summary: "Prefetch halfwords by predicate, .D vector offsets",
		Word: 0xc460a000, Form: ExtFormSvePrefetch, SveMode: ExtMemVecOff, SveShift: 1, SveBase: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: PRFH (vector, no modifier); inst_gen.go + arm64sveenc.s"},
	{Name: "ZPRFW", Summary: "Prefetch words by predicate, .D vector offsets",
		Word: 0xc460c000, Form: ExtFormSvePrefetch, SveMode: ExtMemVecOff, SveShift: 2, SveBase: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: PRFW (vector, no modifier); inst_gen.go + arm64sveenc.s"},
	{Name: "ZPRFD", Summary: "Prefetch doublewords by predicate, .D vector offsets",
		Word: 0xc460e000, Form: ExtFormSvePrefetch, SveMode: ExtMemVecOff, SveShift: 3, SveBase: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: PRFD (vector, no modifier); inst_gen.go + arm64sveenc.s"},
	{Name: "ZPRFB", Summary: "Prefetch bytes by predicate, modified .S vector offsets",
		Word: 0x84200000, Form: ExtFormSvePrefetch, SveMode: ExtMemVecModOff, SveShift: 0, SveBase: ExtArrS, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: PRFB (vector, modifier); inst_gen.go + arm64sveenc.s"},
	{Name: "ZPRFH", Summary: "Prefetch halfwords by predicate, modified .S vector offsets",
		Word: 0x84202000, Form: ExtFormSvePrefetch, SveMode: ExtMemVecModOff, SveShift: 1, SveBase: ExtArrS, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: PRFH (vector, modifier); inst_gen.go + arm64sveenc.s"},
	{Name: "ZPRFW", Summary: "Prefetch words by predicate, modified .S vector offsets",
		Word: 0x84204000, Form: ExtFormSvePrefetch, SveMode: ExtMemVecModOff, SveShift: 2, SveBase: ExtArrS, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: PRFW (vector, modifier); inst_gen.go + arm64sveenc.s"},
	{Name: "ZPRFD", Summary: "Prefetch doublewords by predicate, modified .S vector offsets",
		Word: 0x84206000, Form: ExtFormSvePrefetch, SveMode: ExtMemVecModOff, SveShift: 3, SveBase: ExtArrS, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: PRFD (vector, modifier); inst_gen.go + arm64sveenc.s"},
	{Name: "ZPRFB", Summary: "Prefetch bytes by predicate, modified .D vector offsets",
		Word: 0xc4200000, Form: ExtFormSvePrefetch, SveMode: ExtMemVecModOff, SveShift: 0, SveBase: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: PRFB (vector, modifier); inst_gen.go + arm64sveenc.s"},
	{Name: "ZPRFH", Summary: "Prefetch halfwords by predicate, modified .D vector offsets",
		Word: 0xc4202000, Form: ExtFormSvePrefetch, SveMode: ExtMemVecModOff, SveShift: 1, SveBase: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: PRFH (vector, modifier); inst_gen.go + arm64sveenc.s"},
	{Name: "ZPRFW", Summary: "Prefetch words by predicate, modified .D vector offsets",
		Word: 0xc4204000, Form: ExtFormSvePrefetch, SveMode: ExtMemVecModOff, SveShift: 2, SveBase: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: PRFW (vector, modifier); inst_gen.go + arm64sveenc.s"},
	{Name: "ZPRFD", Summary: "Prefetch doublewords by predicate, modified .D vector offsets",
		Word: 0xc4206000, Form: ExtFormSvePrefetch, SveMode: ExtMemVecModOff, SveShift: 3, SveBase: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: PRFD (vector, modifier); inst_gen.go + arm64sveenc.s"},
	{Name: "ZPRFB", Summary: "Prefetch bytes by predicate, .S vector bases with byte offset",
		Word: 0x8400e000, Form: ExtFormSvePrefetch, SveMode: ExtMemImm, SveShift: 0, SveBase: ExtArrS, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: PRFB (vector, immediate); inst_gen.go + arm64sveenc.s"},
	{Name: "ZPRFH", Summary: "Prefetch halfwords by predicate, .S vector bases with byte offset",
		Word: 0x8480e000, Form: ExtFormSvePrefetch, SveMode: ExtMemImm, SveShift: 1, SveBase: ExtArrS, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: PRFH (vector, immediate); inst_gen.go + arm64sveenc.s"},
	{Name: "ZPRFW", Summary: "Prefetch words by predicate, .S vector bases with byte offset",
		Word: 0x8500e000, Form: ExtFormSvePrefetch, SveMode: ExtMemImm, SveShift: 2, SveBase: ExtArrS, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: PRFW (vector, immediate); inst_gen.go + arm64sveenc.s"},
	{Name: "ZPRFD", Summary: "Prefetch doublewords by predicate, .S vector bases with byte offset",
		Word: 0x8580e000, Form: ExtFormSvePrefetch, SveMode: ExtMemImm, SveShift: 3, SveBase: ExtArrS, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: PRFD (vector, immediate); inst_gen.go + arm64sveenc.s"},
	{Name: "ZPRFB", Summary: "Prefetch bytes by predicate, .D vector bases with byte offset",
		Word: 0xc400e000, Form: ExtFormSvePrefetch, SveMode: ExtMemImm, SveShift: 0, SveBase: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: PRFB (vector, immediate); inst_gen.go + arm64sveenc.s"},
	{Name: "ZPRFH", Summary: "Prefetch halfwords by predicate, .D vector bases with byte offset",
		Word: 0xc480e000, Form: ExtFormSvePrefetch, SveMode: ExtMemImm, SveShift: 1, SveBase: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: PRFH (vector, immediate); inst_gen.go + arm64sveenc.s"},
	{Name: "ZPRFW", Summary: "Prefetch words by predicate, .D vector bases with byte offset",
		Word: 0xc500e000, Form: ExtFormSvePrefetch, SveMode: ExtMemImm, SveShift: 2, SveBase: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: PRFW (vector, immediate); inst_gen.go + arm64sveenc.s"},
	{Name: "ZPRFD", Summary: "Prefetch doublewords by predicate, .D vector bases with byte offset",
		Word: 0xc580e000, Form: ExtFormSvePrefetch, SveMode: ExtMemImm, SveShift: 3, SveBase: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: PRFD (vector, immediate); inst_gen.go + arm64sveenc.s"},

	// --- the SVE2.1 copy, duplication and extract forms --------------------------
	//
	// The copy family fills a vector.s active lanes from one scalar source:
	// a general or SIMD register (ZCPY and its width twins), a signed imm8
	// with the optional LSL #8 (the immediate copy), or an indexed lane of
	// another vector (the indexed duplication, whose arrangement names the
	// index field the size specifier leaves free).  The mask duplication
	// carries the AArch64 logical immediate over the element, the byte
	// extract slides a window over one vector or a consecutive pair, and
	// the predicate extract widens half of a predicate-as-counter into a
	// predicate or a consecutive pair of them.

	{Name: "ZCPY", Summary: "Copy a general register into the active lanes, merging",
		Word: 0x05e8a000, Form: ExtFormZCopyScalar, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: CPY (scalar) as ZCPY; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSNC cpy, Rn_SP"},
	{Name: "ZCPYW", Summary: "Copy a W general register into the active lanes, merging",
		Word: 0x0528a000, Form: ExtFormZCopyScalar, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: CPY (scalar, W register) as ZCPYW; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSNC cpy, Rn_SP"},
	{Name: "ZCPYB", Summary: "Copy a SIMD register into the active byte lanes, merging",
		Word: 0x05208000, Form: ExtFormZCopyScalar, Arr: ExtArrB, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: CPY (SIMD&FP scalar, .B) as ZCPYB; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSNC cpy, mov alias"},
	{Name: "ZCPYH", Summary: "Copy a SIMD register into the active halfword lanes, merging",
		Word: 0x05608000, Form: ExtFormZCopyScalar, Arr: ExtArrH, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: CPY (SIMD&FP scalar, .H) as ZCPYH; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSNC cpy, mov alias"},
	{Name: "ZCPYS", Summary: "Copy a SIMD register into the active word lanes, merging",
		Word: 0x05a08000, Form: ExtFormZCopyScalar, Arr: ExtArrS, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: CPY (SIMD&FP scalar, .S) as ZCPYS; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSNC cpy, mov alias"},
	{Name: "ZCPYD", Summary: "Copy a SIMD register into the active doubleword lanes, merging",
		Word: 0x05e08000, Form: ExtFormZCopyScalar, Arr: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: CPY (SIMD&FP scalar, .D) as ZCPYD; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSNC cpy, mov alias"},
	{Name: "ZCPY", Summary: "Copy a signed immediate into the active lanes, merging",
		Word: 0x05104000, Form: ExtFormZCopyImm, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: CPY (immediate, merging); binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSNC cpy, sve_cpy, mov alias"},
	{Name: "ZCPY", Summary: "Copy a signed immediate into the active lanes, zeroing",
		Word: 0x05100000, Form: ExtFormZCopyImm, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: CPY (immediate, zeroing); binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSNC cpy, sve_cpy, mov alias"},

	// The SVE2.1 duplication's class word carries the constant bit 13 beside
	// the size one-hot at 20..16 (the toolchain's fixedBits 0x05202000), and
	// the lane index rides the window's free bits above the one-hot with its
	// top two bits delegated to the imm2 field at 23..22: SveShift names the
	// first free bit, 21 - SveShift the count of them.
	{Name: "ZDUP", Summary: "Duplicate one indexed byte lane across the destination",
		Word: 0x05212000, Form: ExtFormZDupIndexed, Arr: ExtArrB, SveShift: 17, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: DUP (indexed); binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN dup, sve_index"},
	{Name: "ZDUP", Summary: "Duplicate one indexed halfword lane across the destination",
		Word: 0x05222000, Form: ExtFormZDupIndexed, Arr: ExtArrH, SveShift: 18, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: DUP (indexed); binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN dup, sve_index"},
	{Name: "ZDUP", Summary: "Duplicate one indexed word lane across the destination",
		Word: 0x05242000, Form: ExtFormZDupIndexed, Arr: ExtArrS, SveShift: 19, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: DUP (indexed); binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN dup, sve_index"},
	{Name: "ZDUP", Summary: "Duplicate one indexed doubleword lane across the destination",
		Word: 0x05282000, Form: ExtFormZDupIndexed, Arr: ExtArrD, SveShift: 20, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: DUP (indexed); binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN dup, sve_index"},
	{Name: "ZDUP", Summary: "Duplicate one indexed quadword lane across the destination",
		Word: 0x05302000, Form: ExtFormZDupIndexed, Arr: ExtArrQ, SveShift: 21, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: DUP (indexed, quadword); binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN dup, sve_index OP_SVE_VV_BHSDQ"},
	{Name: "ZDUPQ", Summary: "Duplicate one indexed byte lane across the destination quad",
		Word: 0x05212400, Form: ExtFormZDupIndexed, Arr: ExtArrB, SveShift: 17, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: DUPQ (indexed); binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p1_SME2p1_INSN dupq"},
	{Name: "ZDUPQ", Summary: "Duplicate one indexed halfword lane across the destination quad",
		Word: 0x05222400, Form: ExtFormZDupIndexed, Arr: ExtArrH, SveShift: 18, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: DUPQ (indexed); binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p1_SME2p1_INSN dupq"},
	{Name: "ZDUPQ", Summary: "Duplicate one indexed word lane across the destination quad",
		Word: 0x05242400, Form: ExtFormZDupIndexed, Arr: ExtArrS, SveShift: 19, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: DUPQ (indexed); binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p1_SME2p1_INSN dupq"},
	{Name: "ZDUPW", Summary: "Duplicate a W general register across the destination",
		Word: 0x05203800, Form: ExtFormZFromGeneral, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: DUP (scalar, W register) as ZDUPW; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN dup, Rn_SP"},

	{Name: "ZDUP", Summary: "Duplicate a signed immediate across the destination",
		Word: 0x2538c000, Form: ExtFormZDupImm, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: DUP (immediate); binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN dup, SVE_ASIMM"},
	{Name: "ZDUPM", Summary: "Duplicate a logical immediate mask across the destination",
		Word: 0x05c00000, Form: ExtFormZDupMask, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: DUPM; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN dupm"},

	{Name: "ZEXT", Summary: "Extract a byte window from the source, read-back destination",
		Word: 0x05200000, Form: ExtFormZExt, Arr: ExtArrB, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: EXT (reading back the destination) as ZEXT; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSNC ext"},
	{Name: "ZEXTQ", Summary: "Extract a byte window from the source, quadword destination",
		Word: 0x05602400, Form: ExtFormZExt, Arr: ExtArrQ, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: EXTQ (reading back the destination) as ZEXTQ; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p1_SME2p1_INSNC extq"},
	{Name: "ZEXT", Summary: "Extract a byte window from a two-register list",
		Word: 0x05600000, Form: ExtFormZExtList, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: EXT (two-register list) as ZEXT; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2_INSN ext"},

	{Name: "PPEXT", Summary: "Extract a half of a predicate-as-counter into a predicate",
		Word: 0x25207010, Form: ExtFormPExt, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J SVE2.1: PEXT; inst_gen.go + arm64sveenc.s"},
	{Name: "PPEXT", Summary: "Extract the halves of a predicate-as-counter into a predicate pair",
		Word: 0x25207410, Form: ExtFormPExtList, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J SVE2.1: PEXT (two destinations); inst_gen.go + arm64sveenc.s"},

	// --- the SVE floating-point precision conversions ---------------------------
	//
	// The FP conversion family changes element size under a governing
	// predicate: the FP-to-FP precision changes (FCVT and its top-only and
	// rounding-toward-odd kin), the FP-to-integer rounding-toward-zero pair
	// and the integer-to-FP signed and unsigned converts.  Source and
	// destination carry different arrangements, so every row names both
	// (SrcArr the source's, Arr the destination's) and the size pair bakes
	// into its own word; the governing predicate is the narrow P0-P7 field
	// and each qualifier is its own row.  Provenance as above: the
	// toolchain encoding table and its generated corpus, both produced
	// from Arm's official ISA description, and the golden test pins every
	// corpus line of the family.
	{Name: "ZFCVT", Summary: "Convert floating-point between precisions, merging",
		Word: 0x6589a000, Form: ExtFormFPConvert, Arr: ExtArrS, SrcArr: ExtArrH, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FCVT as ZFCVT; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFCVT", Summary: "Convert floating-point between precisions, zeroing",
		Word: 0x649aa000, Form: ExtFormFPConvert, Arr: ExtArrS, SrcArr: ExtArrH, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2,
		Ref: "ARM DDI 0487J SVE2.2: FCVT (zeroing) as ZFCVT; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFCVT", Summary: "Convert floating-point between precisions, merging",
		Word: 0x65c9a000, Form: ExtFormFPConvert, Arr: ExtArrD, SrcArr: ExtArrH, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FCVT as ZFCVT; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFCVT", Summary: "Convert floating-point between precisions, zeroing",
		Word: 0x64daa000, Form: ExtFormFPConvert, Arr: ExtArrD, SrcArr: ExtArrH, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2,
		Ref: "ARM DDI 0487J SVE2.2: FCVT (zeroing) as ZFCVT; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFCVT", Summary: "Convert floating-point between precisions, merging",
		Word: 0x6588a000, Form: ExtFormFPConvert, Arr: ExtArrH, SrcArr: ExtArrS, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FCVT as ZFCVT; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFCVT", Summary: "Convert floating-point between precisions, zeroing",
		Word: 0x649a8000, Form: ExtFormFPConvert, Arr: ExtArrH, SrcArr: ExtArrS, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2,
		Ref: "ARM DDI 0487J SVE2.2: FCVT (zeroing) as ZFCVT; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFCVT", Summary: "Convert floating-point between precisions, merging",
		Word: 0x65cba000, Form: ExtFormFPConvert, Arr: ExtArrD, SrcArr: ExtArrS, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FCVT as ZFCVT; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFCVT", Summary: "Convert floating-point between precisions, zeroing",
		Word: 0x64dae000, Form: ExtFormFPConvert, Arr: ExtArrD, SrcArr: ExtArrS, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2,
		Ref: "ARM DDI 0487J SVE2.2: FCVT (zeroing) as ZFCVT; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFCVT", Summary: "Convert floating-point between precisions, merging",
		Word: 0x65c8a000, Form: ExtFormFPConvert, Arr: ExtArrH, SrcArr: ExtArrD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FCVT as ZFCVT; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFCVT", Summary: "Convert floating-point between precisions, zeroing",
		Word: 0x64da8000, Form: ExtFormFPConvert, Arr: ExtArrH, SrcArr: ExtArrD, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2,
		Ref: "ARM DDI 0487J SVE2.2: FCVT (zeroing) as ZFCVT; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFCVT", Summary: "Convert floating-point between precisions, merging",
		Word: 0x65caa000, Form: ExtFormFPConvert, Arr: ExtArrS, SrcArr: ExtArrD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FCVT as ZFCVT; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFCVT", Summary: "Convert floating-point between precisions, zeroing",
		Word: 0x64dac000, Form: ExtFormFPConvert, Arr: ExtArrS, SrcArr: ExtArrD, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2,
		Ref: "ARM DDI 0487J SVE2.2: FCVT (zeroing) as ZFCVT; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFCVTLT", Summary: "Convert floating-point to wider precision, top elements only, merging",
		Word: 0x6489a000, Form: ExtFormFPConvert, Arr: ExtArrS, SrcArr: ExtArrH, PgQual: ExtQualMerging, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J: FCVTLT as ZFCVTLT; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFCVTLT", Summary: "Convert floating-point to wider precision, top elements only, zeroing",
		Word: 0x6481a000, Form: ExtFormFPConvert, Arr: ExtArrS, SrcArr: ExtArrH, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FCVTLT (predicated, zeroing) as ZFCVTLT; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p2_SME2p2_INSN fcvtlt"},
	{Name: "ZFCVTLT", Summary: "Convert floating-point to wider precision, top elements only, merging",
		Word: 0x64cba000, Form: ExtFormFPConvert, Arr: ExtArrD, SrcArr: ExtArrS, PgQual: ExtQualMerging, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J: FCVTLT as ZFCVTLT; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFCVTLT", Summary: "Convert floating-point to wider precision, top elements only, zeroing",
		Word: 0x64c3a000, Form: ExtFormFPConvert, Arr: ExtArrD, SrcArr: ExtArrS, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FCVTLT (predicated, zeroing) as ZFCVTLT; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p2_SME2p2_INSN fcvtlt"},
	{Name: "ZFCVTNT", Summary: "Convert floating-point to narrower precision, top elements only, merging",
		Word: 0x6488a000, Form: ExtFormFPConvert, Arr: ExtArrH, SrcArr: ExtArrS, PgQual: ExtQualMerging, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J: FCVTNT as ZFCVTNT; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFCVTNT", Summary: "Convert floating-point to narrower precision, top elements only, zeroing",
		Word: 0x6480a000, Form: ExtFormFPConvert, Arr: ExtArrH, SrcArr: ExtArrS, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FCVTNT (predicated, zeroing) as ZFCVTNT; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p2_SME2p2_INSN fcvtnt"},
	{Name: "ZFCVTNT", Summary: "Convert floating-point to narrower precision, top elements only, merging",
		Word: 0x64caa000, Form: ExtFormFPConvert, Arr: ExtArrS, SrcArr: ExtArrD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J: FCVTNT as ZFCVTNT; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFCVTNT", Summary: "Convert floating-point to narrower precision, top elements only, zeroing",
		Word: 0x64c2a000, Form: ExtFormFPConvert, Arr: ExtArrS, SrcArr: ExtArrD, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FCVTNT (predicated, zeroing) as ZFCVTNT; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p2_SME2p2_INSN fcvtnt"},
	{Name: "ZFCVTX", Summary: "Convert single to double rounding toward odd, merging",
		Word: 0x650aa000, Form: ExtFormFPConvert, Arr: ExtArrS, SrcArr: ExtArrD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J: FCVTX as ZFCVTX; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFCVTX", Summary: "Convert single to double rounding toward odd, zeroing",
		Word: 0x641ac000, Form: ExtFormFPConvert, Arr: ExtArrS, SrcArr: ExtArrD, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FCVTX (predicated, zeroing) as ZFCVTX; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p2_SME2p2_INSN fcvtx"},
	{Name: "ZFCVTXNT", Summary: "Convert single to double rounding toward odd, top elements only, merging",
		Word: 0x640aa000, Form: ExtFormFPConvert, Arr: ExtArrS, SrcArr: ExtArrD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J: FCVTXNT as ZFCVTXNT; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFCVTXNT", Summary: "Convert single to double rounding toward odd, top elements only, zeroing",
		Word: 0x6402a000, Form: ExtFormFPConvert, Arr: ExtArrS, SrcArr: ExtArrD, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FCVTXNT (predicated, zeroing) as ZFCVTXNT; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p2_SME2p2_INSN fcvtxnt"},
	{Name: "ZFCVTZS", Summary: "Convert floating-point to signed integer, rounding toward zero, merging",
		Word: 0x655aa000, Form: ExtFormFPConvert, Arr: ExtArrH, SrcArr: ExtArrH, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FCVTZS as ZFCVTZS; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFCVTZS", Summary: "Convert floating-point to signed integer, rounding toward zero, zeroing",
		Word: 0x645ec000, Form: ExtFormFPConvert, Arr: ExtArrH, SrcArr: ExtArrH, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FCVTZS (predicated, zeroing) as ZFCVTZS; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p2_SME2p2_INSN fcvtzs"},
	{Name: "ZFCVTZS", Summary: "Convert floating-point to signed integer, rounding toward zero, merging",
		Word: 0x655ca000, Form: ExtFormFPConvert, Arr: ExtArrS, SrcArr: ExtArrH, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FCVTZS as ZFCVTZS; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFCVTZS", Summary: "Convert floating-point to signed integer, rounding toward zero, zeroing",
		Word: 0x645f8000, Form: ExtFormFPConvert, Arr: ExtArrS, SrcArr: ExtArrH, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FCVTZS (predicated, zeroing) as ZFCVTZS; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p2_SME2p2_INSN fcvtzs"},
	{Name: "ZFCVTZS", Summary: "Convert floating-point to signed integer, rounding toward zero, merging",
		Word: 0x655ea000, Form: ExtFormFPConvert, Arr: ExtArrD, SrcArr: ExtArrH, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FCVTZS as ZFCVTZS; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFCVTZS", Summary: "Convert floating-point to signed integer, rounding toward zero, zeroing",
		Word: 0x645fc000, Form: ExtFormFPConvert, Arr: ExtArrD, SrcArr: ExtArrH, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FCVTZS (predicated, zeroing) as ZFCVTZS; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p2_SME2p2_INSN fcvtzs"},
	{Name: "ZFCVTZS", Summary: "Convert floating-point to signed integer, rounding toward zero, merging",
		Word: 0x659ca000, Form: ExtFormFPConvert, Arr: ExtArrS, SrcArr: ExtArrS, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FCVTZS as ZFCVTZS; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFCVTZS", Summary: "Convert floating-point to signed integer, rounding toward zero, zeroing",
		Word: 0x649f8000, Form: ExtFormFPConvert, Arr: ExtArrS, SrcArr: ExtArrS, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FCVTZS (predicated, zeroing) as ZFCVTZS; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p2_SME2p2_INSN fcvtzs"},
	{Name: "ZFCVTZS", Summary: "Convert floating-point to signed integer, rounding toward zero, merging",
		Word: 0x65dca000, Form: ExtFormFPConvert, Arr: ExtArrD, SrcArr: ExtArrS, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FCVTZS as ZFCVTZS; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFCVTZS", Summary: "Convert floating-point to signed integer, rounding toward zero, zeroing",
		Word: 0x64df8000, Form: ExtFormFPConvert, Arr: ExtArrD, SrcArr: ExtArrS, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FCVTZS (predicated, zeroing) as ZFCVTZS; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p2_SME2p2_INSN fcvtzs"},
	{Name: "ZFCVTZS", Summary: "Convert floating-point to signed integer, rounding toward zero, merging",
		Word: 0x65d8a000, Form: ExtFormFPConvert, Arr: ExtArrS, SrcArr: ExtArrD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FCVTZS as ZFCVTZS; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFCVTZS", Summary: "Convert floating-point to signed integer, rounding toward zero, zeroing",
		Word: 0x64de8000, Form: ExtFormFPConvert, Arr: ExtArrS, SrcArr: ExtArrD, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FCVTZS (predicated, zeroing) as ZFCVTZS; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p2_SME2p2_INSN fcvtzs"},
	{Name: "ZFCVTZS", Summary: "Convert floating-point to signed integer, rounding toward zero, merging",
		Word: 0x65dea000, Form: ExtFormFPConvert, Arr: ExtArrD, SrcArr: ExtArrD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FCVTZS as ZFCVTZS; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFCVTZS", Summary: "Convert floating-point to signed integer, rounding toward zero, zeroing",
		Word: 0x64dfc000, Form: ExtFormFPConvert, Arr: ExtArrD, SrcArr: ExtArrD, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FCVTZS (predicated, zeroing) as ZFCVTZS; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p2_SME2p2_INSN fcvtzs"},
	{Name: "ZFCVTZU", Summary: "Convert floating-point to unsigned integer, rounding toward zero, merging",
		Word: 0x655ba000, Form: ExtFormFPConvert, Arr: ExtArrH, SrcArr: ExtArrH, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FCVTZU as ZFCVTZU; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFCVTZU", Summary: "Convert floating-point to unsigned integer, rounding toward zero, zeroing",
		Word: 0x645ee000, Form: ExtFormFPConvert, Arr: ExtArrH, SrcArr: ExtArrH, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FCVTZU (predicated, zeroing) as ZFCVTZU; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p2_SME2p2_INSN fcvtzu"},
	{Name: "ZFCVTZU", Summary: "Convert floating-point to unsigned integer, rounding toward zero, merging",
		Word: 0x655da000, Form: ExtFormFPConvert, Arr: ExtArrS, SrcArr: ExtArrH, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FCVTZU as ZFCVTZU; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFCVTZU", Summary: "Convert floating-point to unsigned integer, rounding toward zero, zeroing",
		Word: 0x645fa000, Form: ExtFormFPConvert, Arr: ExtArrS, SrcArr: ExtArrH, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FCVTZU (predicated, zeroing) as ZFCVTZU; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p2_SME2p2_INSN fcvtzu"},
	{Name: "ZFCVTZU", Summary: "Convert floating-point to unsigned integer, rounding toward zero, merging",
		Word: 0x655fa000, Form: ExtFormFPConvert, Arr: ExtArrD, SrcArr: ExtArrH, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FCVTZU as ZFCVTZU; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFCVTZU", Summary: "Convert floating-point to unsigned integer, rounding toward zero, zeroing",
		Word: 0x645fe000, Form: ExtFormFPConvert, Arr: ExtArrD, SrcArr: ExtArrH, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FCVTZU (predicated, zeroing) as ZFCVTZU; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p2_SME2p2_INSN fcvtzu"},
	{Name: "ZFCVTZU", Summary: "Convert floating-point to unsigned integer, rounding toward zero, merging",
		Word: 0x659da000, Form: ExtFormFPConvert, Arr: ExtArrS, SrcArr: ExtArrS, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FCVTZU as ZFCVTZU; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFCVTZU", Summary: "Convert floating-point to unsigned integer, rounding toward zero, zeroing",
		Word: 0x649fa000, Form: ExtFormFPConvert, Arr: ExtArrS, SrcArr: ExtArrS, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FCVTZU (predicated, zeroing) as ZFCVTZU; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p2_SME2p2_INSN fcvtzu"},
	{Name: "ZFCVTZU", Summary: "Convert floating-point to unsigned integer, rounding toward zero, merging",
		Word: 0x65dda000, Form: ExtFormFPConvert, Arr: ExtArrD, SrcArr: ExtArrS, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FCVTZU as ZFCVTZU; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFCVTZU", Summary: "Convert floating-point to unsigned integer, rounding toward zero, zeroing",
		Word: 0x64dfa000, Form: ExtFormFPConvert, Arr: ExtArrD, SrcArr: ExtArrS, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FCVTZU (predicated, zeroing) as ZFCVTZU; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p2_SME2p2_INSN fcvtzu"},
	{Name: "ZFCVTZU", Summary: "Convert floating-point to unsigned integer, rounding toward zero, merging",
		Word: 0x65d9a000, Form: ExtFormFPConvert, Arr: ExtArrS, SrcArr: ExtArrD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FCVTZU as ZFCVTZU; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFCVTZU", Summary: "Convert floating-point to unsigned integer, rounding toward zero, zeroing",
		Word: 0x64dea000, Form: ExtFormFPConvert, Arr: ExtArrS, SrcArr: ExtArrD, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FCVTZU (predicated, zeroing) as ZFCVTZU; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p2_SME2p2_INSN fcvtzu"},
	{Name: "ZFCVTZU", Summary: "Convert floating-point to unsigned integer, rounding toward zero, merging",
		Word: 0x65dfa000, Form: ExtFormFPConvert, Arr: ExtArrD, SrcArr: ExtArrD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FCVTZU as ZFCVTZU; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFCVTZU", Summary: "Convert floating-point to unsigned integer, rounding toward zero, zeroing",
		Word: 0x64dfe000, Form: ExtFormFPConvert, Arr: ExtArrD, SrcArr: ExtArrD, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FCVTZU (predicated, zeroing) as ZFCVTZU; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p2_SME2p2_INSN fcvtzu"},
	{Name: "ZSCVTF", Summary: "Convert signed integer to floating-point, merging",
		Word: 0x6552a000, Form: ExtFormFPConvert, Arr: ExtArrH, SrcArr: ExtArrH, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: SCVTF as ZSCVTF; inst_gen.go + arm64sveenc.s"},
	{Name: "ZSCVTF", Summary: "Convert signed integer to floating-point, zeroing",
		Word: 0x645cc000, Form: ExtFormFPConvert, Arr: ExtArrH, SrcArr: ExtArrH, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2,
		Ref: "ARM DDI 0487J SVE2.2: SCVTF (zeroing) as ZSCVTF; inst_gen.go + arm64sveenc.s"},
	{Name: "ZSCVTF", Summary: "Convert signed integer to floating-point, merging",
		Word: 0x6554a000, Form: ExtFormFPConvert, Arr: ExtArrH, SrcArr: ExtArrS, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: SCVTF as ZSCVTF; inst_gen.go + arm64sveenc.s"},
	{Name: "ZSCVTF", Summary: "Convert signed integer to floating-point, zeroing",
		Word: 0x645d8000, Form: ExtFormFPConvert, Arr: ExtArrH, SrcArr: ExtArrS, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2,
		Ref: "ARM DDI 0487J SVE2.2: SCVTF (zeroing) as ZSCVTF; inst_gen.go + arm64sveenc.s"},
	{Name: "ZSCVTF", Summary: "Convert signed integer to floating-point, merging",
		Word: 0x6594a000, Form: ExtFormFPConvert, Arr: ExtArrS, SrcArr: ExtArrS, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: SCVTF as ZSCVTF; inst_gen.go + arm64sveenc.s"},
	{Name: "ZSCVTF", Summary: "Convert signed integer to floating-point, zeroing",
		Word: 0x649d8000, Form: ExtFormFPConvert, Arr: ExtArrS, SrcArr: ExtArrS, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2,
		Ref: "ARM DDI 0487J SVE2.2: SCVTF (zeroing) as ZSCVTF; inst_gen.go + arm64sveenc.s"},
	{Name: "ZSCVTF", Summary: "Convert signed integer to floating-point, merging",
		Word: 0x65d0a000, Form: ExtFormFPConvert, Arr: ExtArrD, SrcArr: ExtArrS, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: SCVTF as ZSCVTF; inst_gen.go + arm64sveenc.s"},
	{Name: "ZSCVTF", Summary: "Convert signed integer to floating-point, zeroing",
		Word: 0x64dc8000, Form: ExtFormFPConvert, Arr: ExtArrD, SrcArr: ExtArrS, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2,
		Ref: "ARM DDI 0487J SVE2.2: SCVTF (zeroing) as ZSCVTF; inst_gen.go + arm64sveenc.s"},
	{Name: "ZSCVTF", Summary: "Convert signed integer to floating-point, merging",
		Word: 0x6556a000, Form: ExtFormFPConvert, Arr: ExtArrH, SrcArr: ExtArrD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: SCVTF as ZSCVTF; inst_gen.go + arm64sveenc.s"},
	{Name: "ZSCVTF", Summary: "Convert signed integer to floating-point, zeroing",
		Word: 0x645dc000, Form: ExtFormFPConvert, Arr: ExtArrH, SrcArr: ExtArrD, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2,
		Ref: "ARM DDI 0487J SVE2.2: SCVTF (zeroing) as ZSCVTF; inst_gen.go + arm64sveenc.s"},
	{Name: "ZSCVTF", Summary: "Convert signed integer to floating-point, merging",
		Word: 0x65d4a000, Form: ExtFormFPConvert, Arr: ExtArrS, SrcArr: ExtArrD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: SCVTF as ZSCVTF; inst_gen.go + arm64sveenc.s"},
	{Name: "ZSCVTF", Summary: "Convert signed integer to floating-point, zeroing",
		Word: 0x64dd8000, Form: ExtFormFPConvert, Arr: ExtArrS, SrcArr: ExtArrD, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2,
		Ref: "ARM DDI 0487J SVE2.2: SCVTF (zeroing) as ZSCVTF; inst_gen.go + arm64sveenc.s"},
	{Name: "ZSCVTF", Summary: "Convert signed integer to floating-point, merging",
		Word: 0x65d6a000, Form: ExtFormFPConvert, Arr: ExtArrD, SrcArr: ExtArrD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: SCVTF as ZSCVTF; inst_gen.go + arm64sveenc.s"},
	{Name: "ZSCVTF", Summary: "Convert signed integer to floating-point, zeroing",
		Word: 0x64ddc000, Form: ExtFormFPConvert, Arr: ExtArrD, SrcArr: ExtArrD, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2,
		Ref: "ARM DDI 0487J SVE2.2: SCVTF (zeroing) as ZSCVTF; inst_gen.go + arm64sveenc.s"},
	{Name: "ZUCVTF", Summary: "Convert unsigned integer to floating-point, merging",
		Word: 0x6553a000, Form: ExtFormFPConvert, Arr: ExtArrH, SrcArr: ExtArrH, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: UCVTF as ZUCVTF; inst_gen.go + arm64sveenc.s"},
	{Name: "ZUCVTF", Summary: "Convert unsigned integer to floating-point, zeroing",
		Word: 0x645ce000, Form: ExtFormFPConvert, Arr: ExtArrH, SrcArr: ExtArrH, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2,
		Ref: "ARM DDI 0487J SVE2.2: UCVTF (zeroing) as ZUCVTF; inst_gen.go + arm64sveenc.s"},
	{Name: "ZUCVTF", Summary: "Convert unsigned integer to floating-point, merging",
		Word: 0x6555a000, Form: ExtFormFPConvert, Arr: ExtArrH, SrcArr: ExtArrS, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: UCVTF as ZUCVTF; inst_gen.go + arm64sveenc.s"},
	{Name: "ZUCVTF", Summary: "Convert unsigned integer to floating-point, zeroing",
		Word: 0x645da000, Form: ExtFormFPConvert, Arr: ExtArrH, SrcArr: ExtArrS, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2,
		Ref: "ARM DDI 0487J SVE2.2: UCVTF (zeroing) as ZUCVTF; inst_gen.go + arm64sveenc.s"},
	{Name: "ZUCVTF", Summary: "Convert unsigned integer to floating-point, merging",
		Word: 0x6595a000, Form: ExtFormFPConvert, Arr: ExtArrS, SrcArr: ExtArrS, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: UCVTF as ZUCVTF; inst_gen.go + arm64sveenc.s"},
	{Name: "ZUCVTF", Summary: "Convert unsigned integer to floating-point, zeroing",
		Word: 0x649da000, Form: ExtFormFPConvert, Arr: ExtArrS, SrcArr: ExtArrS, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2,
		Ref: "ARM DDI 0487J SVE2.2: UCVTF (zeroing) as ZUCVTF; inst_gen.go + arm64sveenc.s"},
	{Name: "ZUCVTF", Summary: "Convert unsigned integer to floating-point, merging",
		Word: 0x65d1a000, Form: ExtFormFPConvert, Arr: ExtArrD, SrcArr: ExtArrS, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: UCVTF as ZUCVTF; inst_gen.go + arm64sveenc.s"},
	{Name: "ZUCVTF", Summary: "Convert unsigned integer to floating-point, zeroing",
		Word: 0x64dca000, Form: ExtFormFPConvert, Arr: ExtArrD, SrcArr: ExtArrS, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2,
		Ref: "ARM DDI 0487J SVE2.2: UCVTF (zeroing) as ZUCVTF; inst_gen.go + arm64sveenc.s"},
	{Name: "ZUCVTF", Summary: "Convert unsigned integer to floating-point, merging",
		Word: 0x6557a000, Form: ExtFormFPConvert, Arr: ExtArrH, SrcArr: ExtArrD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: UCVTF as ZUCVTF; inst_gen.go + arm64sveenc.s"},
	{Name: "ZUCVTF", Summary: "Convert unsigned integer to floating-point, zeroing",
		Word: 0x645de000, Form: ExtFormFPConvert, Arr: ExtArrH, SrcArr: ExtArrD, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2,
		Ref: "ARM DDI 0487J SVE2.2: UCVTF (zeroing) as ZUCVTF; inst_gen.go + arm64sveenc.s"},
	{Name: "ZUCVTF", Summary: "Convert unsigned integer to floating-point, merging",
		Word: 0x65d5a000, Form: ExtFormFPConvert, Arr: ExtArrS, SrcArr: ExtArrD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: UCVTF as ZUCVTF; inst_gen.go + arm64sveenc.s"},
	{Name: "ZUCVTF", Summary: "Convert unsigned integer to floating-point, zeroing",
		Word: 0x64dda000, Form: ExtFormFPConvert, Arr: ExtArrS, SrcArr: ExtArrD, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2,
		Ref: "ARM DDI 0487J SVE2.2: UCVTF (zeroing) as ZUCVTF; inst_gen.go + arm64sveenc.s"},
	{Name: "ZUCVTF", Summary: "Convert unsigned integer to floating-point, merging",
		Word: 0x65d7a000, Form: ExtFormFPConvert, Arr: ExtArrD, SrcArr: ExtArrD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: UCVTF as ZUCVTF; inst_gen.go + arm64sveenc.s"},
	{Name: "ZUCVTF", Summary: "Convert unsigned integer to floating-point, zeroing",
		Word: 0x64dde000, Form: ExtFormFPConvert, Arr: ExtArrD, SrcArr: ExtArrD, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2,
		Ref: "ARM DDI 0487J SVE2.2: UCVTF (zeroing) as ZUCVTF; inst_gen.go + arm64sveenc.s"},

	// The SVE2.1 conversions from a two-register list: the consecutive
	// pair spells the wide sources, the narrow destination sits one
	// element step below, and both arrangements bake into the row.
	{Name: "ZBFCVTN", Summary: "Convert BFloat16 halfwords from a register pair to bytes",
		Word: 0x650a3800, Form: ExtFormZConvList, Arr: ExtArrB, SrcArr: ExtArrH, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: BFCVTN (FP8 convert), FEAT_FP8 as ZBFCVTN; binutils-gdb 2.46.1 aarch64-tbl.h: FP8_SVE2_INSN bfcvtn"},
	{Name: "ZFCVTN", Summary: "Convert halfwords from a register pair to bytes",
		Word: 0x650a3000, Form: ExtFormZConvList, Arr: ExtArrB, SrcArr: ExtArrH, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FCVTN (FP8 convert), FEAT_FP8 as ZFCVTN; binutils-gdb 2.46.1 aarch64-tbl.h: FP8_SVE2_INSN fcvtn"},
	{Name: "ZFCVTNB", Summary: "Convert words from a register pair to bytes, bottom halves",
		Word: 0x650a3400, Form: ExtFormZConvList, Arr: ExtArrB, SrcArr: ExtArrS, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FCVTNB (FP8 convert, bottom), FEAT_FP8 as ZFCVTNB; binutils-gdb 2.46.1 aarch64-tbl.h: FP8_SVE2_INSN fcvtnb"},
	{Name: "ZFCVTNT", Summary: "Convert words from a register pair to bytes, top halves",
		Word: 0x650a3c00, Form: ExtFormZConvList, Arr: ExtArrB, SrcArr: ExtArrS, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FCVTNT (FP8 convert, top), FEAT_FP8 as ZFCVTNT; binutils-gdb 2.46.1 aarch64-tbl.h: FP8_SVE2_INSN fcvtnt"},
	{Name: "ZSQCVTN", Summary: "Convert signed words from a register pair to halfwords, saturating",
		Word: 0x45314000, Form: ExtFormZConvList, Arr: ExtArrH, SrcArr: ExtArrS, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J SVE2.1: SQCVTN; inst_gen.go + arm64sveenc.s"},
	{Name: "ZSQCVTUN", Summary: "Convert unsigned words from a register pair to halfwords, saturating",
		Word: 0x45315000, Form: ExtFormZConvList, Arr: ExtArrH, SrcArr: ExtArrS, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J SVE2.1: SQCVTUN; inst_gen.go + arm64sveenc.s"},
	{Name: "ZUQCVTN", Summary: "Convert unsigned words from a register pair to halfwords, saturating, unsigned result",
		Word: 0x45314800, Form: ExtFormZConvList, Arr: ExtArrH, SrcArr: ExtArrS, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J SVE2.1: UQCVTN; inst_gen.go + arm64sveenc.s"},

	// --- the SVE floating-point immediate forms ----------------------------------
	//
	// The FP immediate arithmetic works against one of the two constants the
	// class fixes (a selector bit at bit 5 picks which), the compare classes
	// test against plus or minus zero alone, and the SVE2.1 copy and
	// duplication carry the full FMOV immediate set in the imm8 field at
	// bits 12..5.  The element size feeds bits 23..22 in every class here,
	// so one row serves all widths of a mnemonic.
	{Name: "ZFADD", Summary: "Add a floating-point constant, 0.5 or 1.0, merging",
		Word: 0x65188000, Form: ExtFormFPImmPred, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FADD (immediate) as ZFADD; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFSUB", Summary: "Subtract a floating-point constant, 0.5 or 1.0, merging",
		Word: 0x65198000, Form: ExtFormFPImmPred, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FSUB (immediate) as ZFSUB; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFSUBR", Summary: "Reverse-subtract a floating-point constant, 0.5 or 1.0, merging",
		Word: 0x651b8000, Form: ExtFormFPImmPred, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FSUBR (immediate) as ZFSUBR; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFMUL", Summary: "Multiply by a floating-point constant, 0.5 or 2.0, merging",
		Word: 0x651a8000, Form: ExtFormFPImmPred, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FMUL (immediate) as ZFMUL; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFMAX", Summary: "Maximum with a floating-point constant, 0.0 or 1.0, merging",
		Word: 0x651e8000, Form: ExtFormFPImmPred, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FMAX (immediate) as ZFMAX; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFMAXNM", Summary: "Maximum number with a floating-point constant, 0.0 or 1.0, merging",
		Word: 0x651c8000, Form: ExtFormFPImmPred, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FMAXNM (immediate) as ZFMAXNM; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFMIN", Summary: "Minimum with a floating-point constant, 0.0 or 1.0, merging",
		Word: 0x651f8000, Form: ExtFormFPImmPred, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FMIN (immediate) as ZFMIN; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFMINNM", Summary: "Minimum number with a floating-point constant, 0.0 or 1.0, merging",
		Word: 0x651d8000, Form: ExtFormFPImmPred, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FMINNM (immediate) as ZFMINNM; inst_gen.go + arm64sveenc.s"},

	// The compares against zero: #0.0, Zn.T, Pg/Z, Pd.T.
	{Name: "ZFCMEQ", Summary: "Compare equal to zero, writing a zeroing predicate",
		Word: 0x65122000, Form: ExtFormFPImmCompare, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FCMEQ (immediate, zero) as ZFCMEQ; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFCMGE", Summary: "Compare greater or equal to zero, writing a zeroing predicate",
		Word: 0x65102000, Form: ExtFormFPImmCompare, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FCMGE (immediate, zero) as ZFCMGE; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFCMGT", Summary: "Compare greater than zero, writing a zeroing predicate",
		Word: 0x65102010, Form: ExtFormFPImmCompare, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FCMGT (immediate, zero) as ZFCMGT; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFCMLE", Summary: "Compare less or equal to zero, writing a zeroing predicate",
		Word: 0x65112010, Form: ExtFormFPImmCompare, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FCMLE (immediate, zero) as ZFCMLE; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFCMLT", Summary: "Compare less than zero, writing a zeroing predicate",
		Word: 0x65112000, Form: ExtFormFPImmCompare, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FCMLT (immediate, zero) as ZFCMLT; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFCMNE", Summary: "Compare not equal to zero, writing a zeroing predicate",
		Word: 0x65132000, Form: ExtFormFPImmCompare, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FCMNE (immediate, zero) as ZFCMNE; inst_gen.go + arm64sveenc.s"},

	// The SVE2.1 copy and duplication of a full FMOV immediate.
	{Name: "ZFCPY", Summary: "Copy a floating-point constant into the active lanes, merging",
		Word: 0x0510c000, Form: ExtFormFPImmCopy, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FCPY (predicated, merging) as ZFCPY; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSNC fcpy"},
	{Name: "ZFDUP", Summary: "Duplicate a floating-point constant across the destination",
		Word: 0x2539c000, Form: ExtFormFPImmDup, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FDUP (immediate, unpredicated) as ZFDUP; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN fdup"},

	// --- the SVE complex and triangular multiply forms ----------------------------
	//
	// The complex classes rotate one source by 90-degree steps before the
	// combine: the predicated multiply-accumulate carries its rotation in
	// two bits at 14..13, the by-element one in two bits at 11..10 beside
	// the index the arrangement narrows, the complex add in one bit at
	// bit 16 (90 or 270 alone), and the SVE2 triangular multiply-add in the
	// imm3 at 18..16.  The element size feeds bits 23..22 everywhere but
	// the by-element rows, whose size bakes into the word with the locked
	// arrangement.
	{Name: "ZFCMLA", Summary: "Complex multiply-accumulate with rotation, by indexed halfwords",
		Word: 0x64a01000, Form: ExtFormFPComplexMulIdx, Arr: ExtArrH, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FCMLA (indexed) as ZFCMLA; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFCMLA", Summary: "Complex multiply-accumulate with rotation, by indexed words",
		Word: 0x64e01000, Form: ExtFormFPComplexMulIdx, Arr: ExtArrS, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FCMLA (indexed) as ZFCMLA; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFCMLA", Summary: "Complex multiply-accumulate with rotation, merging",
		Word: 0x64000000, Form: ExtFormFPComplexMul, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FCMLA (vectors) as ZFCMLA; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFCADD", Summary: "Complex add with a 90 or 270 degree rotation, merging",
		Word: 0x64008000, Form: ExtFormFPComplexAdd, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: FCADD as ZFCADD; inst_gen.go + arm64sveenc.s"},
	{Name: "ZFTMAD", Summary: "Triangular multiply-add with a rotated source",
		Word: 0x65108000, Form: ExtFormFPTmad, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FTMAD (predicated) as ZFTMAD; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSNC ftmad"},

	// --- the SVE2.1 residual dump tail: the predicated arithmetic wall ----
	//
	// The SVE2.1 dump's predicated destructive forms, the halves, maxima,
	// saturating and shift-by-register families over the merging qualifier,
	// the divides and the pairwise maxima beside their immediate and
	// bitwise-immediate aliases, the integer multiply-accumulates and the
	// match and histogram compares.  Every class word is the corpus row's
	// own encoding with its operand and size fields masked; the golden
	// tests pin the corpus lines.

	{Name: "ZSHADD", Summary: "Signed halving add, over a governing predicate",
		Word: 0x44108000, Form: ExtFormZPredicatedSource, Size: extSizeBHSD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: SHADD (predicated, merging) as ZSHADD; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2_INSNC shadd"},
	{Name: "ZSHSUB", Summary: "Signed halving subtract, over a governing predicate",
		Word: 0x44128000, Form: ExtFormZPredicatedSource, Size: extSizeBHSD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: SHSUB (predicated, merging) as ZSHSUB; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2_INSNC shsub"},
	{Name: "ZSHSUBR", Summary: "Signed halving reversed subtract, over a governing predicate",
		Word: 0x44168000, Form: ExtFormZPredicatedSource, Size: extSizeBHSD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: SHSUBR (predicated, merging) as ZSHSUBR; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2_INSNC shsubr"},
	{Name: "ZUHADD", Summary: "Unsigned halving add, over a governing predicate",
		Word: 0x44118000, Form: ExtFormZPredicatedSource, Size: extSizeBHSD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: UHADD (predicated, merging) as ZUHADD; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2_INSNC uhadd"},
	{Name: "ZUHSUB", Summary: "Unsigned halving subtract, over a governing predicate",
		Word: 0x44138000, Form: ExtFormZPredicatedSource, Size: extSizeBHSD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: UHSUB (predicated, merging) as ZUHSUB; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2_INSNC uhsub"},
	{Name: "ZUHSUBR", Summary: "Unsigned halving reversed subtract, over a governing predicate",
		Word: 0x44178000, Form: ExtFormZPredicatedSource, Size: extSizeBHSD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: UHSUBR (predicated, merging) as ZUHSUBR; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2_INSNC uhsubr"},
	{Name: "ZSRHADD", Summary: "Signed rounding halving add, over a governing predicate",
		Word: 0x44148000, Form: ExtFormZPredicatedSource, Size: extSizeBHSD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: SRHADD (predicated, merging) as ZSRHADD; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2_INSNC srhadd"},
	{Name: "ZURHADD", Summary: "Unsigned rounding halving add, over a governing predicate",
		Word: 0x44158000, Form: ExtFormZPredicatedSource, Size: extSizeBHSD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: URHADD (predicated, merging) as ZURHADD; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2_INSNC urhadd"},
	{Name: "ZSMAX", Summary: "Signed maximum, over a governing predicate",
		Word: 0x04080000, Form: ExtFormZPredicatedSource, Size: extSizeBHSD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: SMAX (predicated); inst_gen.go + arm64sveenc.s"},
	{Name: "ZSMIN", Summary: "Signed minimum, over a governing predicate",
		Word: 0x040a0000, Form: ExtFormZPredicatedSource, Size: extSizeBHSD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: SMIN (predicated); inst_gen.go + arm64sveenc.s"},
	{Name: "ZUMAX", Summary: "Unsigned maximum, over a governing predicate",
		Word: 0x04090000, Form: ExtFormZPredicatedSource, Size: extSizeBHSD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: UMAX (predicated); inst_gen.go + arm64sveenc.s"},
	{Name: "ZUMIN", Summary: "Unsigned minimum, over a governing predicate",
		Word: 0x040b0000, Form: ExtFormZPredicatedSource, Size: extSizeBHSD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: UMIN (predicated); inst_gen.go + arm64sveenc.s"},
	{Name: "ZSMAXP", Summary: "Signed pairwise maximum, over a governing predicate",
		Word: 0x4414a000, Form: ExtFormZPredicatedSource, Size: extSizeBHSD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: SMAXP (predicated, merging) as ZSMAXP; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2_INSNC smaxp"},
	{Name: "ZSMINP", Summary: "Signed pairwise minimum, over a governing predicate",
		Word: 0x4416a000, Form: ExtFormZPredicatedSource, Size: extSizeBHSD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: SMINP (predicated, merging) as ZSMINP; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2_INSNC sminp"},
	{Name: "ZUMAXP", Summary: "Unsigned pairwise maximum, over a governing predicate",
		Word: 0x4415a000, Form: ExtFormZPredicatedSource, Size: extSizeBHSD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: UMAXP (predicated, merging) as ZUMAXP; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2_INSNC umaxp"},
	{Name: "ZUMINP", Summary: "Unsigned pairwise minimum, over a governing predicate",
		Word: 0x4417a000, Form: ExtFormZPredicatedSource, Size: extSizeBHSD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: UMINP (predicated, merging) as ZUMINP; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2_INSNC uminp"},
	{Name: "ZSMULH", Summary: "Signed multiply high, over a governing predicate",
		Word: 0x04120000, Form: ExtFormZPredicatedSource, Size: extSizeBHSD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: SMULH (predicated); inst_gen.go + arm64sveenc.s"},
	{Name: "ZUMULH", Summary: "Unsigned multiply high, over a governing predicate",
		Word: 0x04130000, Form: ExtFormZPredicatedSource, Size: extSizeBHSD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: UMULH (predicated); inst_gen.go + arm64sveenc.s"},
	{Name: "ZUABD", Summary: "Unsigned absolute difference, over a governing predicate",
		Word: 0x040d0000, Form: ExtFormZPredicatedSource, Size: extSizeBHSD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: UABD (predicated); inst_gen.go + arm64sveenc.s"},
	{Name: "ZSQADD", Summary: "Signed saturating add, over a governing predicate",
		Word: 0x44188000, Form: ExtFormZPredicatedSource, Size: extSizeBHSD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J: SQADD (predicated); inst_gen.go + arm64sveenc.s"},
	{Name: "ZSQSUB", Summary: "Signed saturating subtract, over a governing predicate",
		Word: 0x441a8000, Form: ExtFormZPredicatedSource, Size: extSizeBHSD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J: SQSUB (predicated); inst_gen.go + arm64sveenc.s"},
	{Name: "ZSQSUBR", Summary: "Signed saturating reversed subtract, over a governing predicate",
		Word: 0x441e8000, Form: ExtFormZPredicatedSource, Size: extSizeBHSD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J: SQSUBR (predicated); inst_gen.go + arm64sveenc.s"},
	{Name: "ZSUQADD", Summary: "Signed saturating accumulate of unsigned, over a governing predicate",
		Word: 0x441c8000, Form: ExtFormZPredicatedSource, Size: extSizeBHSD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J: SUQADD (predicated); inst_gen.go + arm64sveenc.s"},
	{Name: "ZUSQADD", Summary: "Unsigned saturating accumulate of signed, over a governing predicate",
		Word: 0x441d8000, Form: ExtFormZPredicatedSource, Size: extSizeBHSD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J: USQADD (predicated); inst_gen.go + arm64sveenc.s"},
	{Name: "ZUQADD", Summary: "Unsigned saturating add, over a governing predicate",
		Word: 0x44198000, Form: ExtFormZPredicatedSource, Size: extSizeBHSD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J: UQADD (predicated); inst_gen.go + arm64sveenc.s"},
	{Name: "ZUQSUB", Summary: "Unsigned saturating subtract, over a governing predicate",
		Word: 0x441b8000, Form: ExtFormZPredicatedSource, Size: extSizeBHSD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J: UQSUB (predicated); inst_gen.go + arm64sveenc.s"},
	{Name: "ZUQSUBR", Summary: "Unsigned saturating reversed subtract, over a governing predicate",
		Word: 0x441f8000, Form: ExtFormZPredicatedSource, Size: extSizeBHSD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J: UQSUBR (predicated); inst_gen.go + arm64sveenc.s"},
	{Name: "ZSQSHL", Summary: "Signed saturating shift left by register, over a governing predicate",
		Word: 0x44088000, Form: ExtFormZPredicatedSource, Size: extSizeBHSD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J: SQSHL (by register, predicated); inst_gen.go + arm64sveenc.s"},
	{Name: "ZSQSHLR", Summary: "Signed saturating reversed shift left by register, over a governing predicate",
		Word: 0x440c8000, Form: ExtFormZPredicatedSource, Size: extSizeBHSD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J: SQSHLR (predicated); inst_gen.go + arm64sveenc.s"},
	{Name: "ZSRSHL", Summary: "Signed rounding shift left by register, over a governing predicate",
		Word: 0x44028000, Form: ExtFormZPredicatedSource, Size: extSizeBHSD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J: SRSHL (predicated); inst_gen.go + arm64sveenc.s"},
	{Name: "ZSRSHLR", Summary: "Signed rounding reversed shift left by register, over a governing predicate",
		Word: 0x44068000, Form: ExtFormZPredicatedSource, Size: extSizeBHSD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J: SRSHLR (predicated); inst_gen.go + arm64sveenc.s"},
	{Name: "ZURSHL", Summary: "Unsigned rounding shift left by register, over a governing predicate",
		Word: 0x44038000, Form: ExtFormZPredicatedSource, Size: extSizeBHSD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J: URSHL (predicated); inst_gen.go + arm64sveenc.s"},
	{Name: "ZURSHLR", Summary: "Unsigned rounding reversed shift left by register, over a governing predicate",
		Word: 0x44078000, Form: ExtFormZPredicatedSource, Size: extSizeBHSD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J: URSHLR (predicated); inst_gen.go + arm64sveenc.s"},
	{Name: "ZSQRSHL", Summary: "Signed saturating rounding shift left by register, over a governing predicate",
		Word: 0x440a8000, Form: ExtFormZPredicatedSource, Size: extSizeBHSD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J: SQRSHL (predicated); inst_gen.go + arm64sveenc.s"},
	{Name: "ZSQRSHLR", Summary: "Signed saturating rounding reversed shift left by register, over a governing predicate",
		Word: 0x440e8000, Form: ExtFormZPredicatedSource, Size: extSizeBHSD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J: SQRSHLR (predicated); inst_gen.go + arm64sveenc.s"},
	{Name: "ZUQSHL", Summary: "Unsigned saturating shift left by register, over a governing predicate",
		Word: 0x44098000, Form: ExtFormZPredicatedSource, Size: extSizeBHSD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J: UQSHL (by register, predicated); inst_gen.go + arm64sveenc.s"},
	{Name: "ZUQSHLR", Summary: "Unsigned saturating reversed shift left by register, over a governing predicate",
		Word: 0x440d8000, Form: ExtFormZPredicatedSource, Size: extSizeBHSD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J: UQSHLR (predicated); inst_gen.go + arm64sveenc.s"},
	{Name: "ZUQRSHL", Summary: "Unsigned saturating rounding shift left by register, over a governing predicate",
		Word: 0x440b8000, Form: ExtFormZPredicatedSource, Size: extSizeBHSD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J: UQRSHL (predicated); inst_gen.go + arm64sveenc.s"},
	{Name: "ZUQRSHLR", Summary: "Unsigned saturating rounding reversed shift left by register, over a governing predicate",
		Word: 0x440f8000, Form: ExtFormZPredicatedSource, Size: extSizeBHSD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J: UQRSHLR (predicated); inst_gen.go + arm64sveenc.s"},
	{Name: "ZSDIV", Summary: "Signed divide, over a governing predicate",
		Word: 0x04140000, Form: ExtFormZPredicatedSource, Size: extSizeBHSD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: SDIV (predicated, merging) as ZSDIV; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSNC sdiv"},
	{Name: "ZSDIVR", Summary: "Signed reversed divide, over a governing predicate",
		Word: 0x04160000, Form: ExtFormZPredicatedSource, Size: extSizeBHSD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: SDIVR (predicated, merging) as ZSDIVR; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSNC sdivr"},
	{Name: "ZUDIV", Summary: "Unsigned divide, over a governing predicate",
		Word: 0x04150000, Form: ExtFormZPredicatedSource, Size: extSizeBHSD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: UDIV (predicated, merging) as ZUDIV; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSNC udiv"},
	{Name: "ZUDIVR", Summary: "Unsigned reversed divide, over a governing predicate",
		Word: 0x04170000, Form: ExtFormZPredicatedSource, Size: extSizeBHSD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: UDIVR (predicated, merging) as ZUDIVR; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSNC udivr"},

	{Name: "ZMUL", Summary: "Z-alias of the immediate form, destination copy spelled",
		Word: 0x2530c000, Form: ExtFormZImmediateSource, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: MUL (immediates) as ZMUL; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSNC mul"},
	{Name: "ZSMAX", Summary: "Signed maximum with an immediate, destination copy spelled",
		Word: 0x2528c000, Form: ExtFormZImmediateSource, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: SMAX (immediates) as ZSMAX; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSNC smax"},
	{Name: "ZSMIN", Summary: "Signed minimum with an immediate, destination copy spelled",
		Word: 0x252ac000, Form: ExtFormZImmediateSource, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: SMIN (immediates) as ZSMIN; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSNC smin"},
	{Name: "ZUMAX", Summary: "Unsigned maximum with an immediate, destination copy spelled",
		Word: 0x2529c000, Form: ExtFormZImmediateSource, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: UMAX (immediates) as ZUMAX; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSNC umax"},
	{Name: "ZUMIN", Summary: "Unsigned minimum with an immediate, destination copy spelled",
		Word: 0x252bc000, Form: ExtFormZImmediateSource, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: UMIN (immediates) as ZUMIN; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSNC umin"},
	{Name: "ZSQADD", Summary: "Signed saturating add with an immediate, destination copy spelled",
		Word: 0x2524c000, Form: ExtFormZImmediateSource, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: SQADD (immediates) as ZSQADD; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSNC sqadd"},
	{Name: "ZSQSUB", Summary: "Signed saturating subtract with an immediate, destination copy spelled",
		Word: 0x2526c000, Form: ExtFormZImmediateSource, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: SQSUB (immediates) as ZSQSUB; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSNC sqsub"},
	{Name: "ZUQADD", Summary: "Unsigned saturating add with an immediate, destination copy spelled",
		Word: 0x2525c000, Form: ExtFormZImmediateSource, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: UQADD (immediates) as ZUQADD; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSNC uqadd"},
	{Name: "ZUQSUB", Summary: "Unsigned saturating subtract with an immediate, destination copy spelled",
		Word: 0x2527c000, Form: ExtFormZImmediateSource, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: UQSUB (immediates) as ZUQSUB; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSNC uqsub"},

	{Name: "ZAND", Summary: "Bitwise and with a logical immediate, destination copy spelled",
		Word: 0x05800000, Form: ExtFormZLogicalSource, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: AND (immediate, unpredicated) as ZAND; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSNC and"},
	{Name: "ZEOR", Summary: "Bitwise exclusive or with a logical immediate, destination copy spelled",
		Word: 0x05400000, Form: ExtFormZLogicalSource, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: EOR (immediate, unpredicated) as ZEOR; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSNC eor"},
	{Name: "ZORR", Summary: "Bitwise or with a logical immediate, destination copy spelled",
		Word: 0x05000000, Form: ExtFormZLogicalSource, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: ORR (immediate, unpredicated) as ZORR; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSNC orr"},

	{Name: "ZMAD", Summary: "Integer multiply-accumulate, accumulator spelled last",
		Word: 0x0400c000, Form: ExtFormZMad, Size: extSizeBHSD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: MAD (predicated, merging) as ZMAD; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSNC mad"},
	{Name: "ZMSB", Summary: "Integer multiply-subtract, accumulator spelled last",
		Word: 0x0400e000, Form: ExtFormZMad, Size: extSizeBHSD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: MSB (predicated, merging) as ZMSB; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSNC msb"},
	{Name: "ZMLA", Summary: "Integer multiply-accumulate, four operands, accumulator spelled last",
		Word: 0x04004000, Form: ExtFormMulAcc, Size: extSizeBHSD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: MLA (multiply-accumulate, four operands) as ZMLA; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSNC mla"},
	{Name: "ZMLS", Summary: "Integer multiply-subtract, four operands, accumulator spelled last",
		Word: 0x04006000, Form: ExtFormMulAcc, Size: extSizeBHSD, PgQual: ExtQualMerging, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: MLS (multiply-accumulate, four operands) as ZMLS; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSNC mls"},
	{Name: "ZHISTCNT", Summary: "Histogram count of matching elements, zeroing predicate",
		Word: 0x4520c000, Form: ExtFormMulAcc, Size: extSizeBHSD, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: HISTCNT; inst_gen.go + arm64sveenc.s"},
	{Name: "ZMATCH", Summary: "Match a vector's elements pairwise, writing a zeroing predicate",
		Word: 0x45208000, Form: ExtFormCompare, Size: extSizeBHSD, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: MATCH; inst_gen.go + arm64sveenc.s"},
	{Name: "ZNMATCH", Summary: "Match a vector's inverted elements pairwise, writing a zeroing predicate",
		Word: 0x45208010, Form: ExtFormCompare, Size: extSizeBHSD, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: NMATCH; inst_gen.go + arm64sveenc.s"},

	// --- the SVE2.1 residual dump tail: the widening multiply wall --------
	//
	// The unpredicated three-vector wall over one shared arrangement, the
	// widening multiply and dot wall whose width pairs the rows lock with
	// their size bits baked (the dot classes do not follow the arrangement
	// ladder there), the wide-source narrowing adds and subtracts, the
	// saturating extracts, the pairwise accumulating lengthens and the
	// integer reciprocal estimates.

	{Name: "ZSMULH", Summary: "Signed multiply high, unpredicated",
		Word: 0x04206800, Form: ExtFormVectorsZm, Size: extSizeBHSD, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: SMULH (vectors, unpredicated) as ZSMULH; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2_INSN smulh"},
	{Name: "ZUMULH", Summary: "Unsigned multiply high, unpredicated",
		Word: 0x04206c00, Form: ExtFormVectorsZm, Size: extSizeBHSD, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: UMULH (vectors, unpredicated) as ZUMULH; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2_INSN umulh"},
	{Name: "ZSQADD", Summary: "Signed saturating add, unpredicated",
		Word: 0x04201000, Form: ExtFormVectorsZm, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: SQADD (vectors, unpredicated) as ZSQADD; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN sqadd"},
	{Name: "ZSQSUB", Summary: "Signed saturating subtract, unpredicated",
		Word: 0x04201800, Form: ExtFormVectorsZm, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: SQSUB (vectors, unpredicated) as ZSQSUB; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN sqsub"},
	{Name: "ZUQADD", Summary: "Unsigned saturating add, unpredicated",
		Word: 0x04201400, Form: ExtFormVectorsZm, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: UQADD (vectors, unpredicated) as ZUQADD; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN uqadd"},
	{Name: "ZUQSUB", Summary: "Unsigned saturating subtract, unpredicated",
		Word: 0x04201c00, Form: ExtFormVectorsZm, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: UQSUB (vectors, unpredicated) as ZUQSUB; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN uqsub"},
	{Name: "ZSQDMULH", Summary: "Signed saturating doubling multiply high, unpredicated",
		Word: 0x04207000, Form: ExtFormVectorsZm, Size: extSizeBHSD, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: SQDMULH (vectors, unpredicated); inst_gen.go + arm64sveenc.s"},
	{Name: "ZSQRDMULH", Summary: "Signed saturating rounding doubling multiply high, unpredicated",
		Word: 0x04207400, Form: ExtFormVectorsZm, Size: extSizeBHSD, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: SQRDMULH (vectors, unpredicated); inst_gen.go + arm64sveenc.s"},
	{Name: "ZSQRDMLAH", Summary: "Signed saturating rounding doubling multiply accumulate, unpredicated",
		Word: 0x44007000, Form: ExtFormVectorsZm, Size: extSizeBHSD, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: SQRDMLAH (vectors, unpredicated); inst_gen.go + arm64sveenc.s"},
	{Name: "ZSQRDMLSH", Summary: "Signed saturating rounding doubling multiply subtract, unpredicated",
		Word: 0x44007400, Form: ExtFormVectorsZm, Size: extSizeBHSD, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: SQRDMLSH (vectors, unpredicated); inst_gen.go + arm64sveenc.s"},
	{Name: "ZSABA", Summary: "Signed absolute difference and accumulate, unpredicated",
		Word: 0x4500f800, Form: ExtFormVectorsZm, Size: extSizeBHSD, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: SABA; inst_gen.go + arm64sveenc.s"},
	{Name: "ZUABA", Summary: "Unsigned absolute difference and accumulate, unpredicated",
		Word: 0x4500fc00, Form: ExtFormVectorsZm, Size: extSizeBHSD, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: UABA; inst_gen.go + arm64sveenc.s"},
	{Name: "ZHISTSEG", Summary: "Histogram segment, unpredicated",
		Word: 0x4520a000, Form: ExtFormVectorsZm, Size: extSizeBHSD, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: HISTSEG; inst_gen.go + arm64sveenc.s"},
	{Name: "ZSCLAMP", Summary: "Clamp signed values between bounds, unpredicated",
		Word: 0x4400c000, Form: ExtFormVectorsZm, Size: extSizeBHSD, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J SVE2.1: SCLAMP; inst_gen.go + arm64sveenc.s"},
	{Name: "ZUCLAMP", Summary: "Clamp unsigned values between bounds, unpredicated",
		Word: 0x4400c400, Form: ExtFormVectorsZm, Size: extSizeBHSD, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J SVE2.1: UCLAMP; inst_gen.go + arm64sveenc.s"},

	{Name: "ZSMULLB", Summary: "Signed multiply long, bottom halves, .B sources to .H",
		Word: 0x45407000, Form: ExtFormWidenMul, Arr: ExtArrB, Arr2: ExtArrH, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: SMULLB; inst_gen.go + arm64sveenc.s"},
	{Name: "ZSMULLT", Summary: "Signed multiply long, top halves, .B sources to .H",
		Word: 0x45407400, Form: ExtFormWidenMul, Arr: ExtArrB, Arr2: ExtArrH, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: SMULLT; inst_gen.go + arm64sveenc.s"},
	{Name: "ZUMULLB", Summary: "Unsigned multiply long, bottom halves, .B sources to .H",
		Word: 0x45407800, Form: ExtFormWidenMul, Arr: ExtArrB, Arr2: ExtArrH, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: UMULLB; inst_gen.go + arm64sveenc.s"},
	{Name: "ZUMULLT", Summary: "Unsigned multiply long, top halves, .B sources to .H",
		Word: 0x45407c00, Form: ExtFormWidenMul, Arr: ExtArrB, Arr2: ExtArrH, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: UMULLT; inst_gen.go + arm64sveenc.s"},
	{Name: "ZSMLALB", Summary: "Signed multiply-add long, bottom halves, .B sources to .H",
		Word: 0x44404000, Form: ExtFormWidenMul, Arr: ExtArrB, Arr2: ExtArrH, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: SMLALB; inst_gen.go + arm64sveenc.s"},
	{Name: "ZSMLALT", Summary: "Signed multiply-add long, top halves, .B sources to .H",
		Word: 0x44404400, Form: ExtFormWidenMul, Arr: ExtArrB, Arr2: ExtArrH, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: SMLALT; inst_gen.go + arm64sveenc.s"},
	{Name: "ZSMLSLB", Summary: "Signed multiply-subtract long, bottom halves, .B sources to .H",
		Word: 0x44405000, Form: ExtFormWidenMul, Arr: ExtArrB, Arr2: ExtArrH, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: SMLSLB; inst_gen.go + arm64sveenc.s"},
	{Name: "ZSMLSLT", Summary: "Signed multiply-subtract long, top halves, .B sources to .H",
		Word: 0x44405400, Form: ExtFormWidenMul, Arr: ExtArrB, Arr2: ExtArrH, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: SMLSLT; inst_gen.go + arm64sveenc.s"},
	{Name: "ZUMLALB", Summary: "Unsigned multiply-add long, bottom halves, .B sources to .H",
		Word: 0x44404800, Form: ExtFormWidenMul, Arr: ExtArrB, Arr2: ExtArrH, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: UMLALB; inst_gen.go + arm64sveenc.s"},
	{Name: "ZUMLALT", Summary: "Unsigned multiply-add long, top halves, .B sources to .H",
		Word: 0x44404c00, Form: ExtFormWidenMul, Arr: ExtArrB, Arr2: ExtArrH, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: UMLALT; inst_gen.go + arm64sveenc.s"},
	{Name: "ZUMLSLB", Summary: "Unsigned multiply-subtract long, bottom halves, .B sources to .H",
		Word: 0x44405800, Form: ExtFormWidenMul, Arr: ExtArrB, Arr2: ExtArrH, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: UMLSLB; inst_gen.go + arm64sveenc.s"},
	{Name: "ZUMLSLT", Summary: "Unsigned multiply-subtract long, top halves, .B sources to .H",
		Word: 0x44405c00, Form: ExtFormWidenMul, Arr: ExtArrB, Arr2: ExtArrH, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: UMLSLT; inst_gen.go + arm64sveenc.s"},
	{Name: "ZSQDMULLB", Summary: "Signed saturating doubling multiply long, bottom halves, .B sources to .H",
		Word: 0x45406000, Form: ExtFormWidenMul, Arr: ExtArrB, Arr2: ExtArrH, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: SQDMULLB; inst_gen.go + arm64sveenc.s"},
	{Name: "ZSQDMULLT", Summary: "Signed saturating doubling multiply long, top halves, .B sources to .H",
		Word: 0x45406400, Form: ExtFormWidenMul, Arr: ExtArrB, Arr2: ExtArrH, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: SQDMULLT; inst_gen.go + arm64sveenc.s"},
	{Name: "ZSQDMLALB", Summary: "Signed saturating doubling multiply-add long, bottom halves, .B sources to .H",
		Word: 0x44406000, Form: ExtFormWidenMul, Arr: ExtArrB, Arr2: ExtArrH, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: SQDMLALB; inst_gen.go + arm64sveenc.s"},
	{Name: "ZSQDMLALT", Summary: "Signed saturating doubling multiply-add long, top halves, .B sources to .H",
		Word: 0x44406400, Form: ExtFormWidenMul, Arr: ExtArrB, Arr2: ExtArrH, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: SQDMLALT; inst_gen.go + arm64sveenc.s"},
	{Name: "ZSQDMLALBT", Summary: "Signed saturating doubling multiply-add long, crossed halves, .B sources to .H",
		Word: 0x44400800, Form: ExtFormWidenMul, Arr: ExtArrB, Arr2: ExtArrH, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: SQDMLALBT (widening vectors) as ZSQDMLALBT; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2_INSNC sqdmlalbt"},
	{Name: "ZSQDMLSLB", Summary: "Signed saturating doubling multiply-subtract long, bottom halves, .B sources to .H",
		Word: 0x44406800, Form: ExtFormWidenMul, Arr: ExtArrB, Arr2: ExtArrH, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: SQDMLSLB; inst_gen.go + arm64sveenc.s"},
	{Name: "ZSQDMLSLT", Summary: "Signed saturating doubling multiply-subtract long, top halves, .B sources to .H",
		Word: 0x44406c00, Form: ExtFormWidenMul, Arr: ExtArrB, Arr2: ExtArrH, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: SQDMLSLT; inst_gen.go + arm64sveenc.s"},
	{Name: "ZSQDMLSLBT", Summary: "Signed saturating doubling multiply-subtract long, crossed halves, .B sources to .H",
		Word: 0x44400c00, Form: ExtFormWidenMul, Arr: ExtArrB, Arr2: ExtArrH, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: SQDMLSLBT (widening vectors) as ZSQDMLSLBT; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2_INSNC sqdmlslbt"},
	{Name: "ZSABALB", Summary: "Signed absolute difference and accumulate long, bottom halves, .B sources to .H",
		Word: 0x4540c000, Form: ExtFormWidenMul, Arr: ExtArrB, Arr2: ExtArrH, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: SABALB; inst_gen.go + arm64sveenc.s"},
	{Name: "ZSABALT", Summary: "Signed absolute difference and accumulate long, top halves, .B sources to .H",
		Word: 0x4540c400, Form: ExtFormWidenMul, Arr: ExtArrB, Arr2: ExtArrH, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: SABALT; inst_gen.go + arm64sveenc.s"},
	{Name: "ZUABALB", Summary: "Unsigned absolute difference and accumulate long, bottom halves, .B sources to .H",
		Word: 0x4540c800, Form: ExtFormWidenMul, Arr: ExtArrB, Arr2: ExtArrH, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: UABALB; inst_gen.go + arm64sveenc.s"},
	{Name: "ZUABALT", Summary: "Unsigned absolute difference and accumulate long, top halves, .B sources to .H",
		Word: 0x4540cc00, Form: ExtFormWidenMul, Arr: ExtArrB, Arr2: ExtArrH, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: UABALT; inst_gen.go + arm64sveenc.s"},

	// The SVE2.3 accumulate pair, one row per width step.  The toolchain's
	// corpus stops at the SVE2 B and T spellings and leaves SABAL and UABAL
	// as TODO lines, so these rows quote Arm's C8.2 descriptions and are
	// byte-checked against the published binutils-gdb 2.46.1 aarch64 table,
	// which lays SABAL at 0x4400d400 and UABAL at 0x4400dc00 with the size
	// field at bits 23..22 naming the destination (.H, .S or .D) and the
	// source one step below, exactly as the B and T twins bake it.
	{Name: "ZSABAL", Summary: "Signed absolute difference and accumulate long, .B sources to .H",
		Word: 0x4440d400, Form: ExtFormWidenMul, Arr: ExtArrB, Arr2: ExtArrH, Feature: ExtFeatureSVE2p3,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: SABAL (vectors); binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p3_SME2p3_INSN sabal"},
	{Name: "ZSABAL", Summary: "Signed absolute difference and accumulate long, .H sources to .S",
		Word: 0x4480d400, Form: ExtFormWidenMul, Arr: ExtArrH, Arr2: ExtArrS, Feature: ExtFeatureSVE2p3,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: SABAL (vectors); binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p3_SME2p3_INSN sabal"},
	{Name: "ZSABAL", Summary: "Signed absolute difference and accumulate long, .S sources to .D",
		Word: 0x44c0d400, Form: ExtFormWidenMul, Arr: ExtArrS, Arr2: ExtArrD, Feature: ExtFeatureSVE2p3,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: SABAL (vectors); binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p3_SME2p3_INSN sabal"},
	{Name: "ZUABAL", Summary: "Unsigned absolute difference and accumulate long, .B sources to .H",
		Word: 0x4440dc00, Form: ExtFormWidenMul, Arr: ExtArrB, Arr2: ExtArrH, Feature: ExtFeatureSVE2p3,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: UABAL (vectors); binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p3_SME2p3_INSN uabal"},
	{Name: "ZUABAL", Summary: "Unsigned absolute difference and accumulate long, .H sources to .S",
		Word: 0x4480dc00, Form: ExtFormWidenMul, Arr: ExtArrH, Arr2: ExtArrS, Feature: ExtFeatureSVE2p3,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: UABAL (vectors); binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p3_SME2p3_INSN uabal"},
	{Name: "ZUABAL", Summary: "Unsigned absolute difference and accumulate long, .S sources to .D",
		Word: 0x44c0dc00, Form: ExtFormWidenMul, Arr: ExtArrS, Arr2: ExtArrD, Feature: ExtFeatureSVE2p3,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: UABAL (vectors); binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p3_SME2p3_INSN uabal"},

	// The SVE2.3 fractional converts, one row per width step.  SCVTFLT and
	// UCVTFLT convert one narrow integer vector into a floating-point
	// vector one element step above, unpredicated and with a single source
	// register: the binutils-gdb 2.46.1 table lays them at 0x650c3800 and
	// 0x650c3c00 beside the scvtf and ucvtf pair, mask 0xff3ffc00 with the
	// size field at bits 23..22 naming the destination (.H, .S or .D) and
	// the source one step below, the same DDI table the accumulate pair
	// above quotes.  No corpus line reaches the wave: the toolchain stops
	// at SVE2.1, so the words carry the published table's byte check alone.
	{Name: "ZSCVTFLT", Summary: "Convert signed integer to floating-point, .B sources to .H",
		Word: 0x654c3800, Form: ExtFormZConvert, Arr: ExtArrH, SrcArr: ExtArrB, Feature: ExtFeatureSVE2p3,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: SCVTFLT; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p3_SME2p3_INSN scvtflt"},
	{Name: "ZSCVTFLT", Summary: "Convert signed integer to floating-point, .H sources to .S",
		Word: 0x658c3800, Form: ExtFormZConvert, Arr: ExtArrS, SrcArr: ExtArrH, Feature: ExtFeatureSVE2p3,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: SCVTFLT; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p3_SME2p3_INSN scvtflt"},
	{Name: "ZSCVTFLT", Summary: "Convert signed integer to floating-point, .S sources to .D",
		Word: 0x65cc3800, Form: ExtFormZConvert, Arr: ExtArrD, SrcArr: ExtArrS, Feature: ExtFeatureSVE2p3,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: SCVTFLT; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p3_SME2p3_INSN scvtflt"},
	{Name: "ZUCVTFLT", Summary: "Convert unsigned integer to floating-point, .B sources to .H",
		Word: 0x654c3c00, Form: ExtFormZConvert, Arr: ExtArrH, SrcArr: ExtArrB, Feature: ExtFeatureSVE2p3,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: UCVTFLT; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p3_SME2p3_INSN ucvtflt"},
	{Name: "ZUCVTFLT", Summary: "Convert unsigned integer to floating-point, .H sources to .S",
		Word: 0x658c3c00, Form: ExtFormZConvert, Arr: ExtArrS, SrcArr: ExtArrH, Feature: ExtFeatureSVE2p3,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: UCVTFLT; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p3_SME2p3_INSN ucvtflt"},
	{Name: "ZUCVTFLT", Summary: "Convert unsigned integer to floating-point, .S sources to .D",
		Word: 0x65cc3c00, Form: ExtFormZConvert, Arr: ExtArrD, SrcArr: ExtArrS, Feature: ExtFeatureSVE2p3,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: UCVTFLT; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p3_SME2p3_INSN ucvtflt"},

	// The SVE2.3 rounding conversions from a register pair, one row per
	// width step: FCVTZSN and FCVTZUN truncate a floating-point pair to
	// signed or unsigned integers one element step below, the pair list
	// shape the SVE2.1 ZFCVTN row already carries.  The binutils-gdb
	// 2.46.1 table lays them at 0x650d3000 and 0x650d3400, mask
	// 0xff3ffc20 with the size field naming the source (.H, .S or .D) and
	// the destination one step below; no corpus line reaches the wave.
	{Name: "ZFCVTZSN", Summary: "Convert floating-point to signed integer, rounding toward zero, from a register pair, .H sources to .B",
		Word: 0x654d3000, Form: ExtFormZConvList, Arr: ExtArrB, SrcArr: ExtArrH, Feature: ExtFeatureSVE2p3,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FCVTZSN; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p3_SME2p3_INSN fcvtzsn"},
	{Name: "ZFCVTZSN", Summary: "Convert floating-point to signed integer, rounding toward zero, from a register pair, .S sources to .H",
		Word: 0x658d3000, Form: ExtFormZConvList, Arr: ExtArrH, SrcArr: ExtArrS, Feature: ExtFeatureSVE2p3,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FCVTZSN; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p3_SME2p3_INSN fcvtzsn"},
	{Name: "ZFCVTZSN", Summary: "Convert floating-point to signed integer, rounding toward zero, from a register pair, .D sources to .S",
		Word: 0x65cd3000, Form: ExtFormZConvList, Arr: ExtArrS, SrcArr: ExtArrD, Feature: ExtFeatureSVE2p3,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FCVTZSN; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p3_SME2p3_INSN fcvtzsn"},
	{Name: "ZFCVTZUN", Summary: "Convert floating-point to unsigned integer, rounding toward zero, from a register pair, .H sources to .B",
		Word: 0x654d3400, Form: ExtFormZConvList, Arr: ExtArrB, SrcArr: ExtArrH, Feature: ExtFeatureSVE2p3,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FCVTZUN; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p3_SME2p3_INSN fcvtzun"},
	{Name: "ZFCVTZUN", Summary: "Convert floating-point to unsigned integer, rounding toward zero, from a register pair, .S sources to .H",
		Word: 0x658d3400, Form: ExtFormZConvList, Arr: ExtArrH, SrcArr: ExtArrS, Feature: ExtFeatureSVE2p3,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FCVTZUN; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p3_SME2p3_INSN fcvtzun"},
	{Name: "ZFCVTZUN", Summary: "Convert floating-point to unsigned integer, rounding toward zero, from a register pair, .D sources to .S",
		Word: 0x65cd3400, Form: ExtFormZConvList, Arr: ExtArrS, SrcArr: ExtArrD, Feature: ExtFeatureSVE2p3,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FCVTZUN; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p3_SME2p3_INSN fcvtzun"},
	{Name: "ZSABDLB", Summary: "Signed absolute difference long, bottom halves, .B sources to .H",
		Word: 0x45403000, Form: ExtFormWidenMul, Arr: ExtArrB, Arr2: ExtArrH, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: SABDLB; inst_gen.go + arm64sveenc.s"},
	{Name: "ZSABDLT", Summary: "Signed absolute difference long, top halves, .B sources to .H",
		Word: 0x45403400, Form: ExtFormWidenMul, Arr: ExtArrB, Arr2: ExtArrH, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: SABDLT; inst_gen.go + arm64sveenc.s"},
	{Name: "ZUABDLB", Summary: "Unsigned absolute difference long, bottom halves, .B sources to .H",
		Word: 0x45403800, Form: ExtFormWidenMul, Arr: ExtArrB, Arr2: ExtArrH, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: UABDLB; inst_gen.go + arm64sveenc.s"},
	{Name: "ZUABDLT", Summary: "Unsigned absolute difference long, top halves, .B sources to .H",
		Word: 0x45403c00, Form: ExtFormWidenMul, Arr: ExtArrB, Arr2: ExtArrH, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: UABDLT; inst_gen.go + arm64sveenc.s"},
	{Name: "ZSADDLB", Summary: "Signed add long, bottom halves, .B sources to .H",
		Word: 0x45400000, Form: ExtFormWidenMul, Arr: ExtArrB, Arr2: ExtArrH, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: SADDLB; inst_gen.go + arm64sveenc.s"},
	{Name: "ZSADDLBT", Summary: "Signed add long, crossed halves, .B sources to .H",
		Word: 0x45408000, Form: ExtFormWidenMul, Arr: ExtArrB, Arr2: ExtArrH, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: SADDLBT; inst_gen.go + arm64sveenc.s"},
	{Name: "ZSADDLT", Summary: "Signed add long, top halves, .B sources to .H",
		Word: 0x45400400, Form: ExtFormWidenMul, Arr: ExtArrB, Arr2: ExtArrH, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: SADDLT; inst_gen.go + arm64sveenc.s"},
	{Name: "ZUADDLB", Summary: "Unsigned add long, bottom halves, .B sources to .H",
		Word: 0x45400800, Form: ExtFormWidenMul, Arr: ExtArrB, Arr2: ExtArrH, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: UADDLB; inst_gen.go + arm64sveenc.s"},
	{Name: "ZUADDLT", Summary: "Unsigned add long, top halves, .B sources to .H",
		Word: 0x45400c00, Form: ExtFormWidenMul, Arr: ExtArrB, Arr2: ExtArrH, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: UADDLT; inst_gen.go + arm64sveenc.s"},
	{Name: "ZSSUBLB", Summary: "Signed subtract long, bottom halves, .B sources to .H",
		Word: 0x45401000, Form: ExtFormWidenMul, Arr: ExtArrB, Arr2: ExtArrH, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: SSUBLB; inst_gen.go + arm64sveenc.s"},
	{Name: "ZSSUBLBT", Summary: "Signed subtract long, bottom then top halves, .B sources to .H",
		Word: 0x45408800, Form: ExtFormWidenMul, Arr: ExtArrB, Arr2: ExtArrH, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: SSUBLBT; inst_gen.go + arm64sveenc.s"},
	{Name: "ZSSUBLT", Summary: "Signed subtract long, top halves, .B sources to .H",
		Word: 0x45401400, Form: ExtFormWidenMul, Arr: ExtArrB, Arr2: ExtArrH, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: SSUBLT; inst_gen.go + arm64sveenc.s"},
	{Name: "ZSSUBLTB", Summary: "Signed subtract long, top then bottom halves, .B sources to .H",
		Word: 0x45408c00, Form: ExtFormWidenMul, Arr: ExtArrB, Arr2: ExtArrH, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: SSUBLTB; inst_gen.go + arm64sveenc.s"},
	{Name: "ZUSUBLB", Summary: "Unsigned subtract long, bottom halves, .B sources to .H",
		Word: 0x45401800, Form: ExtFormWidenMul, Arr: ExtArrB, Arr2: ExtArrH, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: USUBLB; inst_gen.go + arm64sveenc.s"},
	{Name: "ZUSUBLT", Summary: "Unsigned subtract long, top halves, .B sources to .H",
		Word: 0x45401c00, Form: ExtFormWidenMul, Arr: ExtArrB, Arr2: ExtArrH, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: USUBLT; inst_gen.go + arm64sveenc.s"},
	{Name: "ZPMUL", Summary: "Polynomial multiply, .B locked",
		Word: 0x04206400, Form: ExtFormVectorsZm, Arr: ExtArrB, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: PMUL; inst_gen.go + arm64sveenc.s"},
	{Name: "ZPMULLB", Summary: "Polynomial multiply long, bottom halves, .B sources to .H",
		Word: 0x45406800, Form: ExtFormWidenMul, Arr: ExtArrB, Arr2: ExtArrH, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: PMULLB; inst_gen.go + arm64sveenc.s"},
	{Name: "ZPMULLB", Summary: "Polynomial multiply long, bottom halves, .D sources to .Q",
		Word: 0x45006800, Form: ExtFormWidenMul, Arr: ExtArrD, Arr2: ExtArrQ, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: PMULLB (double-length); inst_gen.go + arm64sveenc.s"},
	{Name: "ZPMULLT", Summary: "Polynomial multiply long, top halves, .B sources to .H",
		Word: 0x45406c00, Form: ExtFormWidenMul, Arr: ExtArrB, Arr2: ExtArrH, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: PMULLT; inst_gen.go + arm64sveenc.s"},
	{Name: "ZPMULLT", Summary: "Polynomial multiply long, top halves, .D sources to .Q",
		Word: 0x45006c00, Form: ExtFormWidenMul, Arr: ExtArrD, Arr2: ExtArrQ, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: PMULLT (double-length); inst_gen.go + arm64sveenc.s"},
	{Name: "ZSMMLA", Summary: "Signed matmul accumulate, .B sources to .S",
		Word: 0x45009800, Form: ExtFormWidenMul, Arr: ExtArrB, Arr2: ExtArrS, Feature: ExtFeatureI8MM,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: SMMLA (widening vectors), FEAT_I8MM as ZSMMLA; binutils-gdb 2.46.1 aarch64-tbl.h: INT8MATMUL_SVE_INSNC smmla"},
	{Name: "ZUMMLA", Summary: "Unsigned matmul accumulate, .B sources to .S",
		Word: 0x45c09800, Form: ExtFormWidenMul, Arr: ExtArrB, Arr2: ExtArrS, Feature: ExtFeatureI8MM,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: UMMLA (widening vectors), FEAT_I8MM as ZUMMLA; binutils-gdb 2.46.1 aarch64-tbl.h: INT8MATMUL_SVE_INSNC ummla"},
	{Name: "ZUSMMLA", Summary: "Unsigned-by-signed matmul accumulate, .B sources to .S",
		Word: 0x45809800, Form: ExtFormWidenMul, Arr: ExtArrB, Arr2: ExtArrS, Feature: ExtFeatureI8MM,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: USMMLA (widening vectors), FEAT_I8MM as ZUSMMLA; binutils-gdb 2.46.1 aarch64-tbl.h: INT8MATMUL_SVE_INSNC usmmla"},
	{Name: "ZSDOT", Summary: "Signed dot product, .H sources to .S",
		Word: 0x4400c800, Form: ExtFormWidenMul, Arr: ExtArrH, Arr2: ExtArrS, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: SDOT (vectors, halfwords); binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p1_SME2_INSNC sdot"},
	{Name: "ZSDOT", Summary: "Signed dot product, .B sources to .S",
		Word: 0x44800000, Form: ExtFormWidenMul, Arr: ExtArrB, Arr2: ExtArrS, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: SDOT (vectors, bytes); binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSNC sdot"},
	{Name: "ZUDOT", Summary: "Unsigned dot product, .H sources to .S",
		Word: 0x4400cc00, Form: ExtFormWidenMul, Arr: ExtArrH, Arr2: ExtArrS, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: UDOT (vectors, halfwords); binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p1_SME2_INSNC udot"},
	{Name: "ZUDOT", Summary: "Unsigned dot product, .B sources to .S",
		Word: 0x44800400, Form: ExtFormWidenMul, Arr: ExtArrB, Arr2: ExtArrS, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: UDOT (vectors, bytes); binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSNC udot"},
	{Name: "ZUSDOT", Summary: "Unsigned-by-signed dot product, .B sources to .S",
		Word: 0x44807800, Form: ExtFormWidenMul, Arr: ExtArrB, Arr2: ExtArrS, Feature: ExtFeatureI8MM,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: USDOT (vectors), FEAT_I8MM; binutils-gdb 2.46.1 aarch64-tbl.h: INT8MATMUL_SVE_INSNC usdot"},
	{Name: "ZFDOT", Summary: "Floating-point dot product, .H sources to .S",
		Word: 0x64208000, Form: ExtFormWidenMul, Arr: ExtArrH, Arr2: ExtArrS, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FDOT (vectors, halfwords); binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p1_SME2_INSNC fdot"},
	{Name: "ZFDOT", Summary: "Floating-point dot product, .B sources to .H",
		Word: 0x64208400, Form: ExtFormWidenMul, Arr: ExtArrB, Arr2: ExtArrH, Feature: ExtFeatureFP8DOT2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FDOT (vectors, bytes to halfwords), FEAT_FP8DOT2; binutils-gdb 2.46.1 aarch64-tbl.h: FP8DOT2_SVE_INSNC fdot"},
	{Name: "ZFDOT", Summary: "Floating-point dot product, .B sources to .S",
		Word: 0x64608400, Form: ExtFormWidenMul, Arr: ExtArrB, Arr2: ExtArrS, Feature: ExtFeatureFP8DOT4,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FDOT (vectors, bytes), FEAT_FP8DOT4; binutils-gdb 2.46.1 aarch64-tbl.h: FP8DOT4_SVE_INSNC fdot"},

	// The widening floating-point multiply-accumulate wall of the same shape:
	// two narrow sources under one arrangement accumulate into the third
	// register one or two steps above (the FMMLA rows also cover the same
	// width triples), each row locking the width pair with its size bits
	// baked.  The words stay pinned by the live GOEXPERIMENT=simd
	// assembler; the gates below are read per row from the published
	// binutils-gdb 2.46.1 table, which does not lay this wall under one
	// wave: the halfword-to-word multiply rides plain SVE2, every
	// byte-source row rides an FP8 gate (FEAT_FP8FMA, FEAT_FP8DOT2,
	// FEAT_FP8DOT4), and the matrix rows split across FEAT_F32MM,
	// FEAT_F64MM, FEAT_SVE_F16F32MM, FEAT_F16MM, FEAT_F8F32MM and
	// FEAT_F8F16MM.  The Ref of each row names its gate macro; the
	// indexed lane forms of the multiply rows stay unregistered, a
	// deliberate omission recorded with the widening indexed multiplies
	// below, while the indexed FDOT and BFDOT rows sit beside them.
	{Name: "ZFMLALB", Summary: "Widening fused multiply-accumulate, bottom halves, .H sources to .S",
		Word: 0x64a08000, Form: ExtFormWidenMul, Arr: ExtArrH, Arr2: ExtArrS, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FMLALB (vectors, halfwords); binutils-gdb 2.46.1 aarch64-tbl.h: SVE2_INSNC fmlalb"},
	{Name: "ZFMLALB", Summary: "Widening fused multiply-accumulate, bottom halves, .B sources to .H",
		Word: 0x64a08800, Form: ExtFormWidenMul, Arr: ExtArrB, Arr2: ExtArrH, Feature: ExtFeatureFP8FMA,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FMLALB (vectors, bytes), FEAT_FP8FMA; binutils-gdb 2.46.1 aarch64-tbl.h: FP8FMA_SVE_INSNC fmlalb"},
	{Name: "ZFMLALT", Summary: "Widening fused multiply-accumulate, top halves, .H sources to .S",
		Word: 0x64a08400, Form: ExtFormWidenMul, Arr: ExtArrH, Arr2: ExtArrS, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FMLALT (vectors, halfwords); binutils-gdb 2.46.1 aarch64-tbl.h: SVE2_INSNC fmlalt"},
	{Name: "ZFMLALT", Summary: "Widening fused multiply-accumulate, top halves, .B sources to .H",
		Word: 0x64a09800, Form: ExtFormWidenMul, Arr: ExtArrB, Arr2: ExtArrH, Feature: ExtFeatureFP8FMA,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FMLALT (vectors, bytes), FEAT_FP8FMA; binutils-gdb 2.46.1 aarch64-tbl.h: FP8FMA_SVE_INSNC fmlalt"},
	{Name: "ZFMLSLB", Summary: "Widening fused multiply-subtract, bottom halves, .H sources to .S",
		Word: 0x64a0a000, Form: ExtFormWidenMul, Arr: ExtArrH, Arr2: ExtArrS, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FMLSLB (vectors); binutils-gdb 2.46.1 aarch64-tbl.h: SVE2_INSNC fmlslb"},
	{Name: "ZFMLSLT", Summary: "Widening fused multiply-subtract, top halves, .H sources to .S",
		Word: 0x64a0a400, Form: ExtFormWidenMul, Arr: ExtArrH, Arr2: ExtArrS, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FMLSLT (vectors); binutils-gdb 2.46.1 aarch64-tbl.h: SVE2_INSNC fmlslt"},
	{Name: "ZFMLALLBB", Summary: "Widening fused multiply-accumulate of byte pairs, bottom and bottom, .B sources to .S",
		Word: 0x64208800, Form: ExtFormWidenMul, Arr: ExtArrB, Arr2: ExtArrS, Feature: ExtFeatureFP8FMA,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FMLALLBB (vectors), FEAT_FP8FMA; binutils-gdb 2.46.1 aarch64-tbl.h: FP8FMA_SVE_INSNC fmlallbb"},
	{Name: "ZFMLALLBT", Summary: "Widening fused multiply-accumulate of byte pairs, bottom and top, .B sources to .S",
		Word: 0x64209800, Form: ExtFormWidenMul, Arr: ExtArrB, Arr2: ExtArrS, Feature: ExtFeatureFP8FMA,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FMLALLBT (vectors), FEAT_FP8FMA; binutils-gdb 2.46.1 aarch64-tbl.h: FP8FMA_SVE_INSNC fmlallbt"},
	{Name: "ZFMLALLTB", Summary: "Widening fused multiply-accumulate of byte pairs, top and bottom, .B sources to .S",
		Word: 0x6420a800, Form: ExtFormWidenMul, Arr: ExtArrB, Arr2: ExtArrS, Feature: ExtFeatureFP8FMA,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FMLALLTB (vectors), FEAT_FP8FMA; binutils-gdb 2.46.1 aarch64-tbl.h: FP8FMA_SVE_INSNC fmlalltb"},
	{Name: "ZFMLALLTT", Summary: "Widening fused multiply-accumulate of byte pairs, top and top, .B sources to .S",
		Word: 0x6420b800, Form: ExtFormWidenMul, Arr: ExtArrB, Arr2: ExtArrS, Feature: ExtFeatureFP8FMA,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FMLALLTT (vectors), FEAT_FP8FMA; binutils-gdb 2.46.1 aarch64-tbl.h: FP8FMA_SVE_INSNC fmlalltt"},
	{Name: "ZFMMLA", Summary: "Floating-point matrix multiply-accumulate, .S sources to .S",
		Word: 0x64a0e400, Form: ExtFormWidenMul, Arr: ExtArrS, Arr2: ExtArrS, Feature: ExtFeatureF32MM,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FMMLA (vectors, singlewords), FEAT_F32MM; binutils-gdb 2.46.1 aarch64-tbl.h: F32MATMUL_SVE_INSNC fmmla"},
	{Name: "ZFMMLA", Summary: "Floating-point matrix multiply-accumulate, .D sources to .D",
		Word: 0x64e0e400, Form: ExtFormWidenMul, Arr: ExtArrD, Arr2: ExtArrD, Feature: ExtFeatureF64MM,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FMMLA (vectors, doublewords), FEAT_F64MM; binutils-gdb 2.46.1 aarch64-tbl.h: F64MATMUL_SVE_INSNC fmmla"},
	{Name: "ZFMMLA", Summary: "Floating-point matrix multiply-accumulate, .H sources to .H",
		Word: 0x64a0e000, Form: ExtFormWidenMul, Arr: ExtArrH, Arr2: ExtArrH, Feature: ExtFeatureF16MM,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FMMLA (vectors, halfwords), the SVE2.2 FEAT_F16MM re-encoding; binutils-gdb 2.46.1 aarch64-tbl.h: F16MM_SVE2p2_INSN fmmla"},
	{Name: "ZFMMLA", Summary: "Floating-point matrix multiply-accumulate, .H sources to .S",
		Word: 0x6420e400, Form: ExtFormWidenMul, Arr: ExtArrH, Arr2: ExtArrS, Feature: ExtFeatureF16F32MM,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FMMLA (vectors, halfwords to singlewords), FEAT_SVE_F16F32MM; binutils-gdb 2.46.1 aarch64-tbl.h: SVE_F16F32MM_INSN fmmla"},
	{Name: "ZFMMLA", Summary: "Floating-point matrix multiply-accumulate, .B sources to .H",
		Word: 0x6460e000, Form: ExtFormWidenMul, Arr: ExtArrB, Arr2: ExtArrH, Feature: ExtFeatureF8F16MM,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FMMLA (vectors, bytes to halfwords), FEAT_F8F16MM; binutils-gdb 2.46.1 aarch64-tbl.h: F8F16MM_SVE2_INSN fmmla"},
	{Name: "ZFMMLA", Summary: "Floating-point matrix multiply-accumulate, .B sources to .S",
		Word: 0x6420e000, Form: ExtFormWidenMul, Arr: ExtArrB, Arr2: ExtArrS, Feature: ExtFeatureF8F32MM,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FMMLA (vectors, bytes), FEAT_F8F32MM; binutils-gdb 2.46.1 aarch64-tbl.h: F8F32MM_SVE2_INSN fmmla"},

	{Name: "ZSADDWB", Summary: "Signed add wide, bottom halves, .D sources to .S",
		Word: 0x45004000, Form: ExtFormAddWide, Size: extSizeBHSD, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: SADDWB; inst_gen.go + arm64sveenc.s"},
	{Name: "ZSADDWT", Summary: "Signed add wide, top halves, .D sources to .S",
		Word: 0x45004400, Form: ExtFormAddWide, Size: extSizeBHSD, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: SADDWT; inst_gen.go + arm64sveenc.s"},
	{Name: "ZUADDWB", Summary: "Unsigned add wide, bottom halves, .D sources to .S",
		Word: 0x45004800, Form: ExtFormAddWide, Size: extSizeBHSD, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: UADDWB; inst_gen.go + arm64sveenc.s"},
	{Name: "ZUADDWT", Summary: "Unsigned add wide, top halves, .D sources to .S",
		Word: 0x45004c00, Form: ExtFormAddWide, Size: extSizeBHSD, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: UADDWT; inst_gen.go + arm64sveenc.s"},
	{Name: "ZSSUBWB", Summary: "Signed subtract wide, bottom halves, .D sources to .S",
		Word: 0x45005000, Form: ExtFormAddWide, Size: extSizeBHSD, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: SSUBWB; inst_gen.go + arm64sveenc.s"},
	{Name: "ZSSUBWT", Summary: "Signed subtract wide, top halves, .D sources to .S",
		Word: 0x45005400, Form: ExtFormAddWide, Size: extSizeBHSD, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: SSUBWT; inst_gen.go + arm64sveenc.s"},
	{Name: "ZUSUBWB", Summary: "Unsigned subtract wide, bottom halves, .D sources to .S",
		Word: 0x45005800, Form: ExtFormAddWide, Size: extSizeBHSD, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: USUBWB; inst_gen.go + arm64sveenc.s"},
	{Name: "ZUSUBWT", Summary: "Unsigned subtract wide, top halves, .D sources to .S",
		Word: 0x45005c00, Form: ExtFormAddWide, Size: extSizeBHSD, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: USUBWT; inst_gen.go + arm64sveenc.s"},

	{Name: "ZSQXTNB", Summary: "Signed saturating extract narrow, bottom halves, .D source to .S",
		Word: 0x45604000, Form: ExtFormExtractNarrow, Arr: ExtArrD, Arr2: ExtArrS, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: SQXTNB (narrowing vectors, bottom) as ZSQXTNB; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2_INSN sqxtnb"},
	{Name: "ZSQXTNT", Summary: "Signed saturating extract narrow, top halves, .D source to .S",
		Word: 0x45604400, Form: ExtFormExtractNarrow, Arr: ExtArrD, Arr2: ExtArrS, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: SQXTNT (narrowing vectors, top) as ZSQXTNT; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2_INSN sqxtnt"},
	{Name: "ZSQXTUNB", Summary: "Signed saturating extract narrow to unsigned, bottom halves, .D source to .S",
		Word: 0x45605000, Form: ExtFormExtractNarrow, Arr: ExtArrD, Arr2: ExtArrS, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: SQXTUNB (narrowing vectors, bottom) as ZSQXTUNB; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2_INSN sqxtunb"},
	{Name: "ZSQXTUNT", Summary: "Signed saturating extract narrow to unsigned, top halves, .D source to .S",
		Word: 0x45605400, Form: ExtFormExtractNarrow, Arr: ExtArrD, Arr2: ExtArrS, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: SQXTUNT (narrowing vectors, top) as ZSQXTUNT; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2_INSN sqxtunt"},
	{Name: "ZUQXTNB", Summary: "Unsigned saturating extract narrow, bottom halves, .D source to .S",
		Word: 0x45604800, Form: ExtFormExtractNarrow, Arr: ExtArrD, Arr2: ExtArrS, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: UQXTNB (narrowing vectors, bottom) as ZUQXTNB; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2_INSN uqxtnb"},
	{Name: "ZUQXTNT", Summary: "Unsigned saturating extract narrow, top halves, .D source to .S",
		Word: 0x45604c00, Form: ExtFormExtractNarrow, Arr: ExtArrD, Arr2: ExtArrS, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: UQXTNT (narrowing vectors, top) as ZUQXTNT; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2_INSN uqxtnt"},

	{Name: "ZSADALP", Summary: "Signed pairwise add and accumulate long, .D source to .S, merging",
		Word: 0x44c4a000, Form: ExtFormAccLong, Arr: ExtArrD, Arr2: ExtArrS, PgQual: ExtQualMerging, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: SADALP (lengthened vectors) as ZSADALP; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2_INSNC sadalp"},
	{Name: "ZUADALP", Summary: "Unsigned pairwise add and accumulate long, .D source to .S, merging",
		Word: 0x44c5a000, Form: ExtFormAccLong, Arr: ExtArrD, Arr2: ExtArrS, PgQual: ExtQualMerging, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: UADALP (lengthened vectors) as ZUADALP; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2_INSNC uadalp"},
	{Name: "ZURECPE", Summary: "Unsigned reciprocal estimate, .S locked, merging",
		Word: 0x4480a400, Form: ExtFormZUnary, Arr: ExtArrS, PgQual: ExtQualMerging, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: URECPE (predicated, merging) as ZURECPE; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2_INSNC urecpe"},
	{Name: "ZURECPE", Summary: "Unsigned reciprocal estimate, .S locked, zeroing",
		Word: 0x4482a400, Form: ExtFormZUnary, Arr: ExtArrS, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: URECPE (predicated, zeroing) as ZURECPE; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p2_SME2p2_INSN urecpe"},
	{Name: "ZURSQRTE", Summary: "Unsigned reciprocal square-root estimate, .S locked, merging",
		Word: 0x4481a400, Form: ExtFormZUnary, Arr: ExtArrS, PgQual: ExtQualMerging, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: URSQRTE (predicated, merging) as ZURSQRTE; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2_INSNC ursqrte"},
	{Name: "ZURSQRTE", Summary: "Unsigned reciprocal square-root estimate, .S locked, zeroing",
		Word: 0x4483a400, Form: ExtFormZUnary, Arr: ExtArrS, PgQual: ExtQualZeroing, Feature: ExtFeatureSVE2p2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: URSQRTE (predicated, zeroing) as ZURSQRTE; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p2_SME2p2_INSN ursqrte"},

	// --- the SVE2.1 residual dump tail: the indexed and rotated wall -------
	//
	// The same-width indexed multiplies (one lane of the first source, the
	// index over the register in the second-source slot), the rotated
	// complex multiplies and adds (the rotation constant leading, baked
	// into the class word per row) and the rotated complex add's read-back
	// shape.  The widening indexed multiplies stay unregistered: their
	// corpus rows encode the lane index halved onto a one-bit field, which
	// no injective mapping reproduces, so the layer refuses them rather
	// than silently mis-encode a written index.  The byte-to-halfword FDOT
	// indexed row shares that split field and stays unregistered with them.

	{Name: "ZMLA", Summary: "Multiply-add, one indexed halfword lane, .H locked",
		Word: 0x44200800, Form: ExtFormIndexed, Arr: ExtArrH, Arr2: ExtArrH, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: MLA (indexed) as ZMLA; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2_INSNC mla"},
	{Name: "ZMLA", Summary: "Multiply-add, one indexed word lane, .S locked",
		Word: 0x44a00800, Form: ExtFormIndexed, Arr: ExtArrS, Arr2: ExtArrS, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: MLA (indexed) as ZMLA; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2_INSNC mla"},
	{Name: "ZMLA", Summary: "Multiply-add, one indexed doubleword lane, .D locked",
		Word: 0x44e00800, Form: ExtFormIndexed, Arr: ExtArrD, Arr2: ExtArrD, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: MLA (indexed) as ZMLA; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2_INSNC mla"},
	{Name: "ZMLS", Summary: "Multiply-subtract, one indexed halfword lane, .H locked",
		Word: 0x44200c00, Form: ExtFormIndexed, Arr: ExtArrH, Arr2: ExtArrH, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: MLS (indexed) as ZMLS; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2_INSNC mls"},
	{Name: "ZMLS", Summary: "Multiply-subtract, one indexed word lane, .S locked",
		Word: 0x44a00c00, Form: ExtFormIndexed, Arr: ExtArrS, Arr2: ExtArrS, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: MLS (indexed) as ZMLS; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2_INSNC mls"},
	{Name: "ZMLS", Summary: "Multiply-subtract, one indexed doubleword lane, .D locked",
		Word: 0x44e00c00, Form: ExtFormIndexed, Arr: ExtArrD, Arr2: ExtArrD, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: MLS (indexed) as ZMLS; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2_INSNC mls"},
	{Name: "ZMUL", Summary: "Multiply, one indexed halfword lane, .H locked",
		Word: 0x4420f800, Form: ExtFormIndexed, Arr: ExtArrH, Arr2: ExtArrH, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: MUL (indexed) as ZMUL; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2_INSN mul"},
	{Name: "ZMUL", Summary: "Multiply, one indexed word lane, .S locked",
		Word: 0x44a0f800, Form: ExtFormIndexed, Arr: ExtArrS, Arr2: ExtArrS, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: MUL (indexed) as ZMUL; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2_INSN mul"},
	{Name: "ZMUL", Summary: "Multiply, one indexed doubleword lane, .D locked",
		Word: 0x44e0f800, Form: ExtFormIndexed, Arr: ExtArrD, Arr2: ExtArrD, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: MUL (indexed) as ZMUL; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2_INSN mul"},
	{Name: "ZSQDMULH", Summary: "Signed saturating doubling multiply high, one indexed halfword lane",
		Word: 0x4420f000, Form: ExtFormIndexed, Arr: ExtArrH, Arr2: ExtArrH, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: SQDMULH (indexed); inst_gen.go + arm64sveenc.s"},
	{Name: "ZSQDMULH", Summary: "Signed saturating doubling multiply high, one indexed word lane",
		Word: 0x44a0f000, Form: ExtFormIndexed, Arr: ExtArrS, Arr2: ExtArrS, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: SQDMULH (indexed); inst_gen.go + arm64sveenc.s"},
	{Name: "ZSQDMULH", Summary: "Signed saturating doubling multiply high, one indexed doubleword lane",
		Word: 0x44e0f000, Form: ExtFormIndexed, Arr: ExtArrD, Arr2: ExtArrD, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: SQDMULH (indexed); inst_gen.go + arm64sveenc.s"},
	{Name: "ZSQRDMULH", Summary: "Signed saturating rounding doubling multiply high, one indexed halfword lane",
		Word: 0x4420f400, Form: ExtFormIndexed, Arr: ExtArrH, Arr2: ExtArrH, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: SQRDMULH (indexed); inst_gen.go + arm64sveenc.s"},
	{Name: "ZSQRDMULH", Summary: "Signed saturating rounding doubling multiply high, one indexed word lane",
		Word: 0x44a0f400, Form: ExtFormIndexed, Arr: ExtArrS, Arr2: ExtArrS, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: SQRDMULH (indexed); inst_gen.go + arm64sveenc.s"},
	{Name: "ZSQRDMULH", Summary: "Signed saturating rounding doubling multiply high, one indexed doubleword lane",
		Word: 0x44e0f400, Form: ExtFormIndexed, Arr: ExtArrD, Arr2: ExtArrD, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: SQRDMULH (indexed); inst_gen.go + arm64sveenc.s"},
	{Name: "ZSQRDMLAH", Summary: "Signed saturating rounding doubling multiply-accumulate, one indexed halfword lane",
		Word: 0x44201000, Form: ExtFormIndexed, Arr: ExtArrH, Arr2: ExtArrH, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: SQRDMLAH (indexed); inst_gen.go + arm64sveenc.s"},
	{Name: "ZSQRDMLAH", Summary: "Signed saturating rounding doubling multiply-accumulate, one indexed word lane",
		Word: 0x44a01000, Form: ExtFormIndexed, Arr: ExtArrS, Arr2: ExtArrS, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: SQRDMLAH (indexed); inst_gen.go + arm64sveenc.s"},
	{Name: "ZSQRDMLAH", Summary: "Signed saturating rounding doubling multiply-accumulate, one indexed doubleword lane",
		Word: 0x44e01000, Form: ExtFormIndexed, Arr: ExtArrD, Arr2: ExtArrD, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: SQRDMLAH (indexed); inst_gen.go + arm64sveenc.s"},
	{Name: "ZSQRDMLSH", Summary: "Signed saturating rounding doubling multiply-subtract, one indexed halfword lane",
		Word: 0x44201400, Form: ExtFormIndexed, Arr: ExtArrH, Arr2: ExtArrH, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: SQRDMLSH (indexed); inst_gen.go + arm64sveenc.s"},
	{Name: "ZSQRDMLSH", Summary: "Signed saturating rounding doubling multiply-subtract, one indexed word lane",
		Word: 0x44a01400, Form: ExtFormIndexed, Arr: ExtArrS, Arr2: ExtArrS, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: SQRDMLSH (indexed); inst_gen.go + arm64sveenc.s"},
	{Name: "ZSQRDMLSH", Summary: "Signed saturating rounding doubling multiply-subtract, one indexed doubleword lane",
		Word: 0x44e01400, Form: ExtFormIndexed, Arr: ExtArrD, Arr2: ExtArrD, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: SQRDMLSH (indexed); inst_gen.go + arm64sveenc.s"},
	{Name: "ZSDOT", Summary: "Signed dot product, one indexed halfword lane, .H source to .S",
		Word: 0x4480c800, Form: ExtFormIndexed, Arr: ExtArrH, Arr2: ExtArrS, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: SDOT (indexed, halfwords); binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p1_SME2_INSNC sdot"},
	{Name: "ZSDOT", Summary: "Signed dot product, one indexed byte lane, .B source to .S",
		Word: 0x44a00000, Form: ExtFormIndexed, Arr: ExtArrB, Arr2: ExtArrS, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: SDOT (indexed, bytes); binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSNC sdot"},
	{Name: "ZSDOT", Summary: "Signed dot product, one indexed halfword lane, .H source to .D",
		Word: 0x44e00000, Form: ExtFormIndexed, Arr: ExtArrH, Arr2: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: SDOT (indexed, doubleword); binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSNC sdot"},
	{Name: "ZUDOT", Summary: "Unsigned dot product, one indexed halfword lane, .H source to .S",
		Word: 0x4480cc00, Form: ExtFormIndexed, Arr: ExtArrH, Arr2: ExtArrS, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: UDOT (indexed, halfwords); binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p1_SME2_INSNC udot"},
	{Name: "ZUDOT", Summary: "Unsigned dot product, one indexed byte lane, .B source to .S",
		Word: 0x44a00400, Form: ExtFormIndexed, Arr: ExtArrB, Arr2: ExtArrS, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: UDOT (indexed, bytes); binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSNC udot"},
	{Name: "ZUDOT", Summary: "Unsigned dot product, one indexed halfword lane, .H source to .D",
		Word: 0x44e00400, Form: ExtFormIndexed, Arr: ExtArrH, Arr2: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: UDOT (indexed, doubleword); binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSNC udot"},
	{Name: "ZSUDOT", Summary: "Signed-by-unsigned dot product, one indexed byte lane, .B source to .S",
		Word: 0x44a01c00, Form: ExtFormIndexed, Arr: ExtArrB, Arr2: ExtArrS, Feature: ExtFeatureI8MM,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: SUDOT (indexed), FEAT_I8MM; binutils-gdb 2.46.1 aarch64-tbl.h: INT8MATMUL_SVE_INSNC sudot"},
	{Name: "ZUSDOT", Summary: "Unsigned-by-signed dot product, one indexed byte lane, .B source to .S",
		Word: 0x44a01800, Form: ExtFormIndexed, Arr: ExtArrB, Arr2: ExtArrS, Feature: ExtFeatureI8MM,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: USDOT (indexed), FEAT_I8MM; binutils-gdb 2.46.1 aarch64-tbl.h: INT8MATMUL_SVE_INSNC usdot"},
	{Name: "ZFDOT", Summary: "Floating-point dot product, one indexed halfword lane, .H source to .S",
		Word: 0x64204000, Form: ExtFormIndexed, Arr: ExtArrH, Arr2: ExtArrS, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FDOT (indexed, halfwords); binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p1_SME2_INSNC fdot"},
	{Name: "ZFDOT", Summary: "Floating-point dot product, one indexed byte lane, .B source to .S",
		Word: 0x64604400, Form: ExtFormIndexed, Arr: ExtArrB, Arr2: ExtArrS, Feature: ExtFeatureFP8DOT4,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FDOT (indexed, bytes), FEAT_FP8DOT4; binutils-gdb 2.46.1 aarch64-tbl.h: FP8DOT4_SVE_INSNC fdot"},
	{Name: "ZBFDOT", Summary: "Dot product of BFloat16 pairs into words, one indexed halfword lane",
		Word: 0x64604000, Form: ExtFormIndexed, Arr: ExtArrH, Arr2: ExtArrS, Feature: ExtFeatureBFloat16,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: BFDOT (indexed), FEAT_BF16; binutils-gdb 2.46.1 aarch64-tbl.h: BFLOAT16_SVE_INSNC bfdot"},
	{Name: "ZBFMLA", Summary: "Multiply-accumulate BFloat16 halfwords, one indexed halfword lane",
		Word: 0x64200800, Form: ExtFormIndexed, Arr: ExtArrH, Arr2: ExtArrH, Feature: ExtFeatureBFloat16,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: BFMLA (indexed), FEAT_SVE_B16B16 as ZBFMLA; binutils-gdb 2.46.1 aarch64-tbl.h: B16B16_SVE2_INSNC bfmla"},
	{Name: "ZBFMLS", Summary: "Multiply-subtract BFloat16 halfwords, one indexed halfword lane",
		Word: 0x64200c00, Form: ExtFormIndexed, Arr: ExtArrH, Arr2: ExtArrH, Feature: ExtFeatureBFloat16,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: BFMLS (indexed), FEAT_SVE_B16B16 as ZBFMLS; binutils-gdb 2.46.1 aarch64-tbl.h: B16B16_SVE2_INSNC bfmls"},
	{Name: "ZBFMUL", Summary: "Multiply BFloat16 halfwords, one indexed halfword lane",
		Word: 0x64202800, Form: ExtFormIndexed, Arr: ExtArrH, Arr2: ExtArrH, Feature: ExtFeatureBFloat16,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: BFMUL (indexed), FEAT_SVE_B16B16 as ZBFMUL; binutils-gdb 2.46.1 aarch64-tbl.h: B16B16_SVE2_INSN bfmul"},
	{Name: "ZFMLA", Summary: "Fused multiply-accumulate halfwords, one indexed halfword lane",
		Word: 0x64200000, Form: ExtFormIndexed, Arr: ExtArrH, Arr2: ExtArrH, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FMLA (indexed) as ZFMLA; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSNC fmla"},
	{Name: "ZFMLA", Summary: "Fused multiply-accumulate words, one indexed word lane",
		Word: 0x64a00000, Form: ExtFormIndexed, Arr: ExtArrS, Arr2: ExtArrS, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FMLA (indexed) as ZFMLA; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSNC fmla"},
	{Name: "ZFMLA", Summary: "Fused multiply-accumulate doublewords, one indexed doubleword lane",
		Word: 0x64e00000, Form: ExtFormIndexed, Arr: ExtArrD, Arr2: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FMLA (indexed) as ZFMLA; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSNC fmla"},
	{Name: "ZFMLS", Summary: "Fused multiply-subtract halfwords, one indexed halfword lane",
		Word: 0x64200400, Form: ExtFormIndexed, Arr: ExtArrH, Arr2: ExtArrH, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FMLS (indexed) as ZFMLS; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSNC fmls"},
	{Name: "ZFMLS", Summary: "Fused multiply-subtract words, one indexed word lane",
		Word: 0x64a00400, Form: ExtFormIndexed, Arr: ExtArrS, Arr2: ExtArrS, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FMLS (indexed) as ZFMLS; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSNC fmls"},
	{Name: "ZFMLS", Summary: "Fused multiply-subtract doublewords, one indexed doubleword lane",
		Word: 0x64e00400, Form: ExtFormIndexed, Arr: ExtArrD, Arr2: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FMLS (indexed) as ZFMLS; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSNC fmls"},
	{Name: "ZFMUL", Summary: "Multiply halfwords, one indexed halfword lane",
		Word: 0x64202000, Form: ExtFormIndexed, Arr: ExtArrH, Arr2: ExtArrH, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FMUL (indexed) as ZFMUL; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN fmul"},
	{Name: "ZFMUL", Summary: "Multiply words, one indexed word lane",
		Word: 0x64a02000, Form: ExtFormIndexed, Arr: ExtArrS, Arr2: ExtArrS, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FMUL (indexed) as ZFMUL; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN fmul"},
	{Name: "ZFMUL", Summary: "Multiply doublewords, one indexed doubleword lane",
		Word: 0x64e02000, Form: ExtFormIndexed, Arr: ExtArrD, Arr2: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: FMUL (indexed) as ZFMUL; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN fmul"},
	{Name: "ZCMLA", Summary: "Complex multiply-accumulate, no rotation, one indexed halfword lane",
		Word: 0x44a06000, Form: ExtFormIndexedRot, Arr: ExtArrH, Arr2: ExtArrH, Rot: 0, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: CMLA (indexed); inst_gen.go + arm64sveenc.s"},
	{Name: "ZCMLA", Summary: "Complex multiply-accumulate, 270-degree rotation, one indexed word lane",
		Word: 0x44e06c00, Form: ExtFormIndexedRot, Arr: ExtArrS, Arr2: ExtArrS, Rot: 270, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: CMLA (indexed); inst_gen.go + arm64sveenc.s"},
	{Name: "ZCMLA", Summary: "Complex multiply-accumulate by a vector, 180-degree rotation",
		Word: 0x44802800, Form: ExtFormRotateVec, Arr: ExtArrS, Arr2: ExtArrS, Rot: 180, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: CMLA (vectors); inst_gen.go + arm64sveenc.s"},
	{Name: "ZCDOT", Summary: "Complex dot product, no rotation, one indexed byte lane, .B source to .S",
		Word: 0x44a04000, Form: ExtFormIndexedRot, Arr: ExtArrB, Arr2: ExtArrS, Rot: 0, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: CDOT (indexed); inst_gen.go + arm64sveenc.s"},
	{Name: "ZCDOT", Summary: "Complex dot product, 270-degree rotation, one indexed halfword lane, .H source to .D",
		Word: 0x44e04c00, Form: ExtFormIndexedRot, Arr: ExtArrH, Arr2: ExtArrD, Rot: 270, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: CDOT (indexed); inst_gen.go + arm64sveenc.s"},
	{Name: "ZCDOT", Summary: "Complex dot product by a vector, 270-degree rotation, .B source to .S",
		Word: 0x44801c00, Form: ExtFormRotateVec, Arr: ExtArrB, Arr2: ExtArrS, Rot: 270, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: CDOT (vectors); inst_gen.go + arm64sveenc.s"},
	{Name: "ZSQRDCMLAH", Summary: "Saturating rounding doubling complex multiply-accumulate, no rotation, one indexed halfword lane",
		Word: 0x44a07000, Form: ExtFormIndexedRot, Arr: ExtArrH, Arr2: ExtArrH, Rot: 0, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: SQRDCMLAH (indexed); inst_gen.go + arm64sveenc.s"},
	{Name: "ZSQRDCMLAH", Summary: "Saturating rounding doubling complex multiply-accumulate, 270-degree rotation, one indexed word lane",
		Word: 0x44e07c00, Form: ExtFormIndexedRot, Arr: ExtArrS, Arr2: ExtArrS, Rot: 270, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: SQRDCMLAH (indexed); inst_gen.go + arm64sveenc.s"},
	{Name: "ZSQRDCMLAH", Summary: "Saturating rounding doubling complex multiply-accumulate by a vector, 180-degree rotation",
		Word: 0x44803800, Form: ExtFormRotateVec, Arr: ExtArrS, Arr2: ExtArrS, Rot: 180, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: SQRDCMLAH (vectors); inst_gen.go + arm64sveenc.s"},
	{Name: "ZCADD", Summary: "Complex add, 270-degree rotation, destination read back",
		Word: 0x4580dc00, Form: ExtFormCAdd, Arr: ExtArrS, Arr2: ExtArrS, Rot: 270, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: CADD; inst_gen.go + arm64sveenc.s"},
	{Name: "ZSQCADD", Summary: "Saturating complex add, 270-degree rotation, destination read back",
		Word: 0x4581dc00, Form: ExtFormCAdd, Arr: ExtArrS, Arr2: ExtArrS, Rot: 270, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: SQCADD; inst_gen.go + arm64sveenc.s"},

	// --- the SVE2.1 residual dump tail: compares and scalars ---------------
	//
	// The compares against an immediate (the reversed HS and HI forms
	// encoding the element-size complement of the constant), the
	// last-active-element reads into SIMD and general registers, the
	// scalar insertions beside them, the element-index constructions and
	// the missing saturating narrowing shift members.

	{Name: "ZSQRSHRUNB", Summary: "Saturating rounding unsigned shift right narrowing from signed, bottom",
		Word: 0x45200800, Form: ExtFormShiftImmNarrow, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: SQRSHRUN (narrowing, immediate); inst_gen.go + arm64sveenc.s"},
	{Name: "ZSQRSHRUNT", Summary: "Saturating rounding unsigned shift right narrowing from signed, top",
		Word: 0x45200c00, Form: ExtFormShiftImmNarrow, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: SQRSHRUN (narrowing, immediate); inst_gen.go + arm64sveenc.s"},

	// The immediate compares re-audited row by row, closing the version
	// hold-out this block carried: the family's published gate is plain
	// SVE.  binutils-gdb 2.46.1 lays every CMP<cc> (immediate) word under
	// _SVE_INSN (SIMM5 for eq, ne, ge, gt, le, lt; SVE_UIMM7 for the
	// reversed hs, hi, lo, ls spellings, whose constants the table reads
	// unsigned and this layer complements), and DDI 0487J's C8.2 places
	// the same ten descriptions among the SVE instructions, not an SVE2
	// wave.  The encodings stay pinned exactly where they were; only the
	// feature label and the reference move to what the tables say.
	{Name: "ZCMPEQ", Summary: "Compare equal against an immediate, writing a zeroing predicate",
		Word: 0x25008000, Form: ExtFormCompareImm, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: CMP<cc> (immediate): CMPEQ; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN cmpeq, SIMM5"},
	{Name: "ZCMPNE", Summary: "Compare not equal against an immediate, writing a zeroing predicate",
		Word: 0x25008010, Form: ExtFormCompareImm, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: CMP<cc> (immediate): CMPNE; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN cmpne, SIMM5"},
	{Name: "ZCMPGE", Summary: "Compare greater or equal against a signed immediate, writing a zeroing predicate",
		Word: 0x25000000, Form: ExtFormCompareImm, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: CMP<cc> (immediate): CMPGE; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN cmpge, SIMM5"},
	{Name: "ZCMPGT", Summary: "Compare strictly greater against a signed immediate, writing a zeroing predicate",
		Word: 0x25000010, Form: ExtFormCompareImm, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: CMP<cc> (immediate): CMPGT; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN cmpgt, SIMM5"},
	{Name: "ZCMPLT", Summary: "Compare strictly less against a signed immediate, writing a zeroing predicate",
		Word: 0x25002000, Form: ExtFormCompareImm, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: CMP<cc> (immediate): CMPLT; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN cmplt, SIMM5"},
	{Name: "ZCMPLE", Summary: "Compare less or equal against a signed immediate, writing a zeroing predicate",
		Word: 0x25002010, Form: ExtFormCompareImm, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: CMP<cc> (immediate): CMPLE; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN cmple, SIMM5"},
	{Name: "ZCMPHS", Summary: "Compare higher or same against an immediate, writing a zeroing predicate",
		Word: 0x24208000, Form: ExtFormCompareImm, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: CMP<cc> (immediate): CMPHS; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN cmphs, SVE_UIMM7"},
	{Name: "ZCMPHI", Summary: "Compare strictly higher against an immediate, writing a zeroing predicate",
		Word: 0x24208010, Form: ExtFormCompareImm, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: CMP<cc> (immediate): CMPHI; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN cmphi, SVE_UIMM7"},
	{Name: "ZCMPLO", Summary: "Compare lower against an immediate, writing a zeroing predicate",
		Word: 0x2420a000, Form: ExtFormCompareImm, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: CMP<cc> (immediate): CMPLO; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN cmplo, SVE_UIMM7"},
	{Name: "ZCMPLS", Summary: "Compare lower or same against an immediate, writing a zeroing predicate",
		Word: 0x2420a010, Form: ExtFormCompareImm, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: CMP<cc> (immediate): CMPLS; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN cmpls, SVE_UIMM7"},

	// The last-active reads re-audited row by row like the compares above:
	// binutils-gdb 2.46.1 lays every LASTA and LASTB spelling, register,
	// SIMD and W destination, under _SVE_INSN with the sve_size_bhsd
	// qualifier, the family's gate being plain SVE.  The wave label these
	// rows carried was a dump-tail provenance, not an oracle; the
	// encodings stay pinned, only the feature label and the reference move.
	{Name: "ZLASTAB", Summary: "Last active byte into a SIMD register",
		Word: 0x05228000, Form: ExtFormLastScalarV, Arr: ExtArrB, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: LASTA (SIMD) as ZLASTAB; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN lasta"},
	{Name: "ZLASTAH", Summary: "Last active halfword into a SIMD register",
		Word: 0x05628000, Form: ExtFormLastScalarV, Arr: ExtArrH, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: LASTA (SIMD); binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN lasta"},
	{Name: "ZLASTAS", Summary: "Last active word into a SIMD register",
		Word: 0x05a28000, Form: ExtFormLastScalarV, Arr: ExtArrS, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: LASTA (SIMD); binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN lasta"},
	{Name: "ZLASTAD", Summary: "Last active doubleword into a SIMD register",
		Word: 0x05e28000, Form: ExtFormLastScalarV, Arr: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: LASTA (SIMD); binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN lasta"},
	{Name: "ZLASTAW", Summary: "Last active byte into a W general register",
		Word: 0x0520a000, Form: ExtFormLastScalarR, Arr: ExtArrB, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: LASTA (W register); binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN lasta"},
	{Name: "ZLASTBB", Summary: "Last active byte of the second partition into a SIMD register",
		Word: 0x05238000, Form: ExtFormLastScalarV, Arr: ExtArrB, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: LASTB (SIMD); binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN lastb"},
	{Name: "ZLASTBH", Summary: "Last active halfword of the second partition into a SIMD register",
		Word: 0x05638000, Form: ExtFormLastScalarV, Arr: ExtArrH, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: LASTB (SIMD); binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN lastb"},
	{Name: "ZLASTBS", Summary: "Last active word of the second partition into a SIMD register",
		Word: 0x05a38000, Form: ExtFormLastScalarV, Arr: ExtArrS, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: LASTB (SIMD); binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN lastb"},
	{Name: "ZLASTBD", Summary: "Last active doubleword of the second partition into a SIMD register",
		Word: 0x05e38000, Form: ExtFormLastScalarV, Arr: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: LASTB (SIMD); binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN lastb"},
	{Name: "ZLASTBW", Summary: "Last active byte of the second partition into a W general register",
		Word: 0x0521a000, Form: ExtFormLastScalarR, Arr: ExtArrB, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: LASTB (W register); binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN lastb"},

	{Name: "ZINSRB", Summary: "Insert a SIMD byte after the last active element",
		Word: 0x05343800, Form: ExtFormInsertScalarV, Arr: ExtArrB, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: INSR (SIMD scalar); binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSNC insr, SVE_Vm"},
	{Name: "ZINSRH", Summary: "Insert a SIMD halfword after the last active element",
		Word: 0x05743800, Form: ExtFormInsertScalarV, Arr: ExtArrH, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: INSR (SIMD scalar); binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSNC insr, SVE_Vm"},
	{Name: "ZINSRS", Summary: "Insert a SIMD word after the last active element",
		Word: 0x05b43800, Form: ExtFormInsertScalarV, Arr: ExtArrS, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: INSR (SIMD scalar); binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSNC insr, SVE_Vm"},
	{Name: "ZINSRD", Summary: "Insert a SIMD doubleword after the last active element",
		Word: 0x05f43800, Form: ExtFormInsertScalarV, Arr: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: INSR (SIMD scalar); binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSNC insr, SVE_Vm"},
	{Name: "ZINSRW", Summary: "Insert a W general-register byte after the last active element",
		Word: 0x05243800, Form: ExtFormInsertScalarR, Arr: ExtArrB, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: INSR (W register); binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSNC insr, SVE_Rm"},

	{Name: "ZINDEX", Summary: "Element index from two general registers, start and step",
		Word: 0x04204c00, Form: ExtFormIndexVec, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: INDEX (scalar plus scalar) as ZINDEX; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN index"},
	{Name: "ZINDEX", Summary: "Element index from a register start and an immediate step",
		Word: 0x04204800, Form: ExtFormIndexVec, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: INDEX (immediate, scalar) as ZINDEX; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN index"},
	{Name: "ZINDEX", Summary: "Element index from an immediate start and a register step",
		Word: 0x04204400, Form: ExtFormIndexVec, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: INDEX (scalar, immediate) as ZINDEX; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN index"},
	{Name: "ZINDEX", Summary: "Element index from two immediates, start and step",
		Word: 0x04204000, Form: ExtFormIndexVec, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: INDEX (immediates) as ZINDEX; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN index"},
	{Name: "ZINDEXW", Summary: "Element index from two general registers, .H locked",
		Word: 0x04204c00, Form: ExtFormIndexVec, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: INDEX (scalar plus scalar) as ZINDEXW; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN index"},
	{Name: "ZINDEXW", Summary: "Element index from a register start and an immediate step, .H locked",
		Word: 0x04204800, Form: ExtFormIndexVec, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: INDEX (immediate, scalar) as ZINDEXW; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN index"},
	{Name: "ZINDEXW", Summary: "Element index from an immediate start and a register step, .H locked",
		Word: 0x04204400, Form: ExtFormIndexVec, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: INDEX (scalar, immediate) as ZINDEXW; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN index"},
	// --- the SVE2.2 predicate tail ----------------------------------------
	//
	// The two-destination while comparisons and their vector-length-
	// multiplied SVE2.2 twins, plus the whole-predicate moves between a
	// vector's low bits and a predicate.  The remaining SVE2.2 shapes the
	// corpus carries (the indexed PMOV spellings, the VLx2 counter, the
	// predicate spills PLDR and PSTR) land in the blocks below, where the
	// encoding table's field layouts pin what the corpus rows alone leave
	// open.

	{Name: "PWHILEGE", Summary: "Build a predicate pair while the signed greater-or-equal comparison holds",
		Word: 0x25205010, Form: ExtFormWhileList, Size: extSizeBHSD, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J SVE2.1: WHILEGE (two destinations); inst_gen.go + arm64sveenc.s"},
	{Name: "PWHILEGT", Summary: "Build a predicate pair while the signed strictly-greater comparison holds",
		Word: 0x25205011, Form: ExtFormWhileList, Size: extSizeBHSD, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J SVE2.1: WHILEGT (two destinations); inst_gen.go + arm64sveenc.s"},
	{Name: "PWHILEHI", Summary: "Build a predicate pair while the unsigned strictly-higher comparison holds",
		Word: 0x25205811, Form: ExtFormWhileList, Size: extSizeBHSD, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J SVE2.1: WHILEHI (two destinations); inst_gen.go + arm64sveenc.s"},
	{Name: "PWHILEHS", Summary: "Build a predicate pair while the unsigned higher-or-same comparison holds",
		Word: 0x25205810, Form: ExtFormWhileList, Size: extSizeBHSD, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J SVE2.1: WHILEHS (two destinations); inst_gen.go + arm64sveenc.s"},
	{Name: "PWHILELE", Summary: "Build a predicate pair while the signed less-or-equal comparison holds",
		Word: 0x25205411, Form: ExtFormWhileList, Size: extSizeBHSD, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J SVE2.1: WHILELE (two destinations); inst_gen.go + arm64sveenc.s"},
	{Name: "PWHILELO", Summary: "Build a predicate pair while the unsigned lower comparison holds",
		Word: 0x25205c10, Form: ExtFormWhileList, Size: extSizeBHSD, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J SVE2.1: WHILELO (two destinations); inst_gen.go + arm64sveenc.s"},
	{Name: "PWHILELS", Summary: "Build a predicate pair while the unsigned lower-or-same comparison holds",
		Word: 0x25205c11, Form: ExtFormWhileList, Size: extSizeBHSD, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J SVE2.1: WHILELS (two destinations); inst_gen.go + arm64sveenc.s"},
	{Name: "PWHILELT", Summary: "Build a predicate pair while the signed strictly-less comparison holds",
		Word: 0x25205410, Form: ExtFormWhileList, Size: extSizeBHSD, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J SVE2.1: WHILELT (two destinations); inst_gen.go + arm64sveenc.s"},

	// The VL-multiplied while comparisons bake two pieces into the word the
	// toolchain's fixedBits spell apart: the class fixes bit 4 to one (its
	// 0x25204010 through 0x25204c18 carry it, as does every corpus row, for
	// instance PWHILEGE VLx4, R21, R9, PN12.H as 34617525) and the VLx4
	// multiplier rides bit 13, the one-bit operand encodeVl1314 in the
	// toolchain's encoding_gen.go fills (VLx2 as zero, VLx4 as one).  These
	// rows accept the x4 spelling alone, so their templates carry both: the
	// class bit and the multiplier, 0x25206010-style words.
	{Name: "PWHILEGE", Summary: "Count down four vector lengths while the signed greater-or-equal comparison holds",
		Word: 0x25206010, Form: ExtFormWhileVL, Size: extSizeBHSD, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J SVE2.1: WHILEGE (VL-multiplied); inst_gen.go + arm64sveenc.s"},
	{Name: "PWHILEGT", Summary: "Count down four vector lengths while the signed strictly-greater comparison holds",
		Word: 0x25206018, Form: ExtFormWhileVL, Size: extSizeBHSD, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J SVE2.1: WHILEGT (VL-multiplied); inst_gen.go + arm64sveenc.s"},
	{Name: "PWHILEHI", Summary: "Count down four vector lengths while the unsigned strictly-higher comparison holds",
		Word: 0x25206818, Form: ExtFormWhileVL, Size: extSizeBHSD, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J SVE2.1: WHILEHI (VL-multiplied); inst_gen.go + arm64sveenc.s"},
	{Name: "PWHILEHS", Summary: "Count down four vector lengths while the unsigned higher-or-same comparison holds",
		Word: 0x25206810, Form: ExtFormWhileVL, Size: extSizeBHSD, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J SVE2.1: WHILEHS (VL-multiplied); inst_gen.go + arm64sveenc.s"},
	{Name: "PWHILELE", Summary: "Count down four vector lengths while the signed less-or-equal comparison holds",
		Word: 0x25206418, Form: ExtFormWhileVL, Size: extSizeBHSD, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J SVE2.1: WHILELE (VL-multiplied); inst_gen.go + arm64sveenc.s"},
	{Name: "PWHILELO", Summary: "Count down four vector lengths while the unsigned lower comparison holds",
		Word: 0x25206c10, Form: ExtFormWhileVL, Size: extSizeBHSD, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J SVE2.1: WHILELO (VL-multiplied); inst_gen.go + arm64sveenc.s"},
	{Name: "PWHILELS", Summary: "Count down four vector lengths while the unsigned lower-or-same comparison holds",
		Word: 0x25206c18, Form: ExtFormWhileVL, Size: extSizeBHSD, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J SVE2.1: WHILELS (VL-multiplied); inst_gen.go + arm64sveenc.s"},
	{Name: "PWHILELT", Summary: "Count down four vector lengths while the signed strictly-less comparison holds",
		Word: 0x25206410, Form: ExtFormWhileVL, Size: extSizeBHSD, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J SVE2.1: WHILELT (VL-multiplied); inst_gen.go + arm64sveenc.s"},

	{Name: "ZPMOV", Summary: "Move a whole predicate into a vector's low bits",
		Word: 0x052a3800, Form: ExtFormPMov, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: PMOV (indexed) as ZPMOV; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p1_SME2p1_INSN pmov"},
	{Name: "ZPMOV", Summary: "Move a vector's low bits into a whole predicate",
		Word: 0x052b3800, Form: ExtFormPMov, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: PMOV (indexed) as ZPMOV; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p1_SME2p1_INSN pmov"},

	// --- the VL-scaled gather loads and scatter stores ------------------------
	//
	// The scalar-plus-immediate addressing mode of the gather family, the
	// (±VL*n)(Rn|SP) shapes: the imm4 multiplier counts signed vector
	// lengths against the scalar base.  The single-register gathers carry
	// their offset-index arrangement locked per row exactly like the pair
	// modes above, the .Q forms included (the 128-bit index rows the corpus
	// shows in this mode alone beyond the pair modes already registered).
	// The multiple-structure LD2-LD4 and ST2-ST4 shapes divide the spelled
	// multiplier by their register count: imm4 counts whole structures, the
	// spelling vector lengths, so a three-register load asks for a multiple
	// of three.  Provenance as above: the toolchain encoding table and its
	// generated corpus, both produced from Arm's official ISA description,
	// and the golden test pins every corpus line byte for byte.
	{Name: "ZLD1B", Summary: "Gather-load bytes, scalar base with a VL-scaled immediate, .B index",
		Word: 0xa400a000, Form: ExtFormSveLoad, SveMode: ExtMemScalVL, SveShift: 0, Arr: ExtArrB, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: gather/scatter (scalar plus immediate, MUL VL); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD1B", Summary: "Gather-load bytes, scalar base with a VL-scaled immediate, .H index",
		Word: 0xa420a000, Form: ExtFormSveLoad, SveMode: ExtMemScalVL, SveShift: 0, Arr: ExtArrH, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: gather/scatter (scalar plus immediate, MUL VL); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD1B", Summary: "Gather-load bytes, scalar base with a VL-scaled immediate, .S index",
		Word: 0xa440a000, Form: ExtFormSveLoad, SveMode: ExtMemScalVL, SveShift: 0, Arr: ExtArrS, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: gather/scatter (scalar plus immediate, MUL VL); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD1B", Summary: "Gather-load bytes, scalar base with a VL-scaled immediate, .D index",
		Word: 0xa460a000, Form: ExtFormSveLoad, SveMode: ExtMemScalVL, SveShift: 0, Arr: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: gather/scatter (scalar plus immediate, MUL VL); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD1D", Summary: "Gather-load doublewords, scalar base with a VL-scaled immediate, .D index",
		Word: 0xa5e0a000, Form: ExtFormSveLoad, SveMode: ExtMemScalVL, SveShift: 3, Arr: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: gather/scatter (scalar plus immediate, MUL VL); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD1D", Summary: "Gather-load doublewords, scalar base with a VL-scaled immediate, .Q index",
		Word: 0xa5902000, Form: ExtFormSveLoad, SveMode: ExtMemScalVL, SveShift: 3, Arr: ExtArrQ, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: LD1D (scalar plus immediate (MUL VL)) as ZLD1D; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p1_INSN ld1d"},
	{Name: "ZLD1H", Summary: "Gather-load halfwords, scalar base with a VL-scaled immediate, .H index",
		Word: 0xa4a0a000, Form: ExtFormSveLoad, SveMode: ExtMemScalVL, SveShift: 1, Arr: ExtArrH, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: gather/scatter (scalar plus immediate, MUL VL); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD1H", Summary: "Gather-load halfwords, scalar base with a VL-scaled immediate, .S index",
		Word: 0xa4c0a000, Form: ExtFormSveLoad, SveMode: ExtMemScalVL, SveShift: 1, Arr: ExtArrS, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: gather/scatter (scalar plus immediate, MUL VL); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD1H", Summary: "Gather-load halfwords, scalar base with a VL-scaled immediate, .D index",
		Word: 0xa4e0a000, Form: ExtFormSveLoad, SveMode: ExtMemScalVL, SveShift: 1, Arr: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: gather/scatter (scalar plus immediate, MUL VL); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD1SB", Summary: "Gather-load sign-extended bytes, scalar base with a VL-scaled immediate, .H index",
		Word: 0xa5c0a000, Form: ExtFormSveLoad, SveMode: ExtMemScalVL, SveShift: 0, Arr: ExtArrH, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: gather/scatter (scalar plus immediate, MUL VL); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD1SB", Summary: "Gather-load sign-extended bytes, scalar base with a VL-scaled immediate, .S index",
		Word: 0xa5a0a000, Form: ExtFormSveLoad, SveMode: ExtMemScalVL, SveShift: 0, Arr: ExtArrS, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: gather/scatter (scalar plus immediate, MUL VL); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD1SB", Summary: "Gather-load sign-extended bytes, scalar base with a VL-scaled immediate, .D index",
		Word: 0xa580a000, Form: ExtFormSveLoad, SveMode: ExtMemScalVL, SveShift: 0, Arr: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: gather/scatter (scalar plus immediate, MUL VL); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD1SH", Summary: "Gather-load sign-extended halfwords, scalar base with a VL-scaled immediate, .S index",
		Word: 0xa520a000, Form: ExtFormSveLoad, SveMode: ExtMemScalVL, SveShift: 1, Arr: ExtArrS, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: gather/scatter (scalar plus immediate, MUL VL); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD1SH", Summary: "Gather-load sign-extended halfwords, scalar base with a VL-scaled immediate, .D index",
		Word: 0xa500a000, Form: ExtFormSveLoad, SveMode: ExtMemScalVL, SveShift: 1, Arr: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: gather/scatter (scalar plus immediate, MUL VL); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD1SW", Summary: "Gather-load sign-extended words, scalar base with a VL-scaled immediate, .D index",
		Word: 0xa480a000, Form: ExtFormSveLoad, SveMode: ExtMemScalVL, SveShift: 2, Arr: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: gather/scatter (scalar plus immediate, MUL VL); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD1W", Summary: "Gather-load words, scalar base with a VL-scaled immediate, .S index",
		Word: 0xa540a000, Form: ExtFormSveLoad, SveMode: ExtMemScalVL, SveShift: 2, Arr: ExtArrS, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: gather/scatter (scalar plus immediate, MUL VL); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD1W", Summary: "Gather-load words, scalar base with a VL-scaled immediate, .D index",
		Word: 0xa560a000, Form: ExtFormSveLoad, SveMode: ExtMemScalVL, SveShift: 2, Arr: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: gather/scatter (scalar plus immediate, MUL VL); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD1W", Summary: "Gather-load words, scalar base with a VL-scaled immediate, .Q index",
		Word: 0xa5102000, Form: ExtFormSveLoad, SveMode: ExtMemScalVL, SveShift: 2, Arr: ExtArrQ, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: LD1W (scalar plus immediate (MUL VL)) as ZLD1W; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p1_INSN ld1w"},
	{Name: "ZST1B", Summary: "Scatter-store bytes, scalar base with a VL-scaled immediate, .D index",
		Word: 0xe460e000, Form: ExtFormSveStore, SveMode: ExtMemScalVL, SveShift: 0, Arr: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: gather/scatter (scalar plus immediate, MUL VL); inst_gen.go + arm64sveenc.s"},
	{Name: "ZST1D", Summary: "Scatter-store doublewords, scalar base with a VL-scaled immediate, .D index",
		Word: 0xe5e0e000, Form: ExtFormSveStore, SveMode: ExtMemScalVL, SveShift: 3, Arr: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: gather/scatter (scalar plus immediate, MUL VL); inst_gen.go + arm64sveenc.s"},
	{Name: "ZST1D", Summary: "Scatter-store doublewords, scalar base with a VL-scaled immediate, .Q index",
		Word: 0xe5c0e000, Form: ExtFormSveStore, SveMode: ExtMemScalVL, SveShift: 3, Arr: ExtArrQ, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: ST1D (scalar plus immediate (MUL VL)) as ZST1D; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p1_INSN st1d"},
	{Name: "ZST1H", Summary: "Scatter-store halfwords, scalar base with a VL-scaled immediate, .D index",
		Word: 0xe4e0e000, Form: ExtFormSveStore, SveMode: ExtMemScalVL, SveShift: 1, Arr: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: gather/scatter (scalar plus immediate, MUL VL); inst_gen.go + arm64sveenc.s"},
	{Name: "ZST1W", Summary: "Scatter-store words, scalar base with a VL-scaled immediate, .D index",
		Word: 0xe560e000, Form: ExtFormSveStore, SveMode: ExtMemScalVL, SveShift: 2, Arr: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: gather/scatter (scalar plus immediate, MUL VL); inst_gen.go + arm64sveenc.s"},
	{Name: "ZST1W", Summary: "Scatter-store words, scalar base with a VL-scaled immediate, .Q index",
		Word: 0xe500e000, Form: ExtFormSveStore, SveMode: ExtMemScalVL, SveShift: 2, Arr: ExtArrQ, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: ST1W (scalar plus immediate (MUL VL)) as ZST1W; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p1_INSN st1w"},
	{Name: "ZLD2B", Summary: "Load 2 scalable vector registers, scalar base with a VL-scaled immediate",
		Word: 0xa420e000, Form: ExtFormSveLoad, SveMode: ExtMemScalVLStruct, SveShift: 0, Arr: ExtArrB, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: ZLD2B (multiple structures, scalar plus immediate); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD2D", Summary: "Load 2 scalable vector registers, scalar base with a VL-scaled immediate",
		Word: 0xa5a0e000, Form: ExtFormSveLoad, SveMode: ExtMemScalVLStruct, SveShift: 3, Arr: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: ZLD2D (multiple structures, scalar plus immediate); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD2H", Summary: "Load 2 scalable vector registers, scalar base with a VL-scaled immediate",
		Word: 0xa4a0e000, Form: ExtFormSveLoad, SveMode: ExtMemScalVLStruct, SveShift: 1, Arr: ExtArrH, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: ZLD2H (multiple structures, scalar plus immediate); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD2Q", Summary: "Load 2 scalable vector registers, scalar base with a VL-scaled immediate",
		Word: 0xa490e000, Form: ExtFormSveLoad, SveMode: ExtMemScalVLStruct, SveShift: 4, Arr: ExtArrQ, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: LD2Q (scalar plus immediate, consecutive registers) as ZLD2Q; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p1_SME2p1_INSN ld2q"},
	{Name: "ZLD2W", Summary: "Load 2 scalable vector registers, scalar base with a VL-scaled immediate",
		Word: 0xa520e000, Form: ExtFormSveLoad, SveMode: ExtMemScalVLStruct, SveShift: 2, Arr: ExtArrS, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: ZLD2W (multiple structures, scalar plus immediate); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD3B", Summary: "Load 3 scalable vector registers, scalar base with a VL-scaled immediate",
		Word: 0xa440e000, Form: ExtFormSveLoad, SveMode: ExtMemScalVLStruct, SveShift: 0, Arr: ExtArrB, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: ZLD3B (multiple structures, scalar plus immediate); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD3D", Summary: "Load 3 scalable vector registers, scalar base with a VL-scaled immediate",
		Word: 0xa5c0e000, Form: ExtFormSveLoad, SveMode: ExtMemScalVLStruct, SveShift: 3, Arr: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: ZLD3D (multiple structures, scalar plus immediate); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD3H", Summary: "Load 3 scalable vector registers, scalar base with a VL-scaled immediate",
		Word: 0xa4c0e000, Form: ExtFormSveLoad, SveMode: ExtMemScalVLStruct, SveShift: 1, Arr: ExtArrH, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: ZLD3H (multiple structures, scalar plus immediate); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD3Q", Summary: "Load 3 scalable vector registers, scalar base with a VL-scaled immediate",
		Word: 0xa510e000, Form: ExtFormSveLoad, SveMode: ExtMemScalVLStruct, SveShift: 4, Arr: ExtArrQ, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: LD3Q (scalar plus immediate, consecutive registers) as ZLD3Q; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p1_SME2p1_INSN ld3q"},
	{Name: "ZLD3W", Summary: "Load 3 scalable vector registers, scalar base with a VL-scaled immediate",
		Word: 0xa540e000, Form: ExtFormSveLoad, SveMode: ExtMemScalVLStruct, SveShift: 2, Arr: ExtArrS, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: ZLD3W (multiple structures, scalar plus immediate); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD4B", Summary: "Load 4 scalable vector registers, scalar base with a VL-scaled immediate",
		Word: 0xa460e000, Form: ExtFormSveLoad, SveMode: ExtMemScalVLStruct, SveShift: 0, Arr: ExtArrB, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: ZLD4B (multiple structures, scalar plus immediate); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD4D", Summary: "Load 4 scalable vector registers, scalar base with a VL-scaled immediate",
		Word: 0xa5e0e000, Form: ExtFormSveLoad, SveMode: ExtMemScalVLStruct, SveShift: 3, Arr: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: ZLD4D (multiple structures, scalar plus immediate); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD4H", Summary: "Load 4 scalable vector registers, scalar base with a VL-scaled immediate",
		Word: 0xa4e0e000, Form: ExtFormSveLoad, SveMode: ExtMemScalVLStruct, SveShift: 1, Arr: ExtArrH, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: ZLD4H (multiple structures, scalar plus immediate); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD4Q", Summary: "Load 4 scalable vector registers, scalar base with a VL-scaled immediate",
		Word: 0xa590e000, Form: ExtFormSveLoad, SveMode: ExtMemScalVLStruct, SveShift: 4, Arr: ExtArrQ, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: LD4Q (scalar plus immediate, consecutive registers) as ZLD4Q; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p1_SME2p1_INSN ld4q"},
	{Name: "ZLD4W", Summary: "Load 4 scalable vector registers, scalar base with a VL-scaled immediate",
		Word: 0xa560e000, Form: ExtFormSveLoad, SveMode: ExtMemScalVLStruct, SveShift: 2, Arr: ExtArrS, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: ZLD4W (multiple structures, scalar plus immediate); inst_gen.go + arm64sveenc.s"},
	{Name: "ZST2B", Summary: "Store 2 scalable vector registers, scalar base with a VL-scaled immediate",
		Word: 0xe430e000, Form: ExtFormSveStore, SveMode: ExtMemScalVLStruct, SveShift: 0, Arr: ExtArrB, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: ZST2B (multiple structures, scalar plus immediate); inst_gen.go + arm64sveenc.s"},
	{Name: "ZST2D", Summary: "Store 2 scalable vector registers, scalar base with a VL-scaled immediate",
		Word: 0xe5b0e000, Form: ExtFormSveStore, SveMode: ExtMemScalVLStruct, SveShift: 3, Arr: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: ZST2D (multiple structures, scalar plus immediate); inst_gen.go + arm64sveenc.s"},
	{Name: "ZST2H", Summary: "Store 2 scalable vector registers, scalar base with a VL-scaled immediate",
		Word: 0xe4b0e000, Form: ExtFormSveStore, SveMode: ExtMemScalVLStruct, SveShift: 1, Arr: ExtArrH, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: ZST2H (multiple structures, scalar plus immediate); inst_gen.go + arm64sveenc.s"},
	{Name: "ZST2Q", Summary: "Store 2 scalable vector registers, scalar base with a VL-scaled immediate",
		Word: 0xe4400000, Form: ExtFormSveStore, SveMode: ExtMemScalVLStruct, SveShift: 4, Arr: ExtArrQ, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: ST2Q (scalar plus immediate, consecutive registers) as ZST2Q; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p1_SME2p1_INSN st2q"},
	{Name: "ZST2W", Summary: "Store 2 scalable vector registers, scalar base with a VL-scaled immediate",
		Word: 0xe530e000, Form: ExtFormSveStore, SveMode: ExtMemScalVLStruct, SveShift: 2, Arr: ExtArrS, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: ZST2W (multiple structures, scalar plus immediate); inst_gen.go + arm64sveenc.s"},
	{Name: "ZST3B", Summary: "Store 3 scalable vector registers, scalar base with a VL-scaled immediate",
		Word: 0xe450e000, Form: ExtFormSveStore, SveMode: ExtMemScalVLStruct, SveShift: 0, Arr: ExtArrB, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: ZST3B (multiple structures, scalar plus immediate); inst_gen.go + arm64sveenc.s"},
	{Name: "ZST3D", Summary: "Store 3 scalable vector registers, scalar base with a VL-scaled immediate",
		Word: 0xe5d0e000, Form: ExtFormSveStore, SveMode: ExtMemScalVLStruct, SveShift: 3, Arr: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: ZST3D (multiple structures, scalar plus immediate); inst_gen.go + arm64sveenc.s"},
	{Name: "ZST3H", Summary: "Store 3 scalable vector registers, scalar base with a VL-scaled immediate",
		Word: 0xe4d0e000, Form: ExtFormSveStore, SveMode: ExtMemScalVLStruct, SveShift: 1, Arr: ExtArrH, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: ZST3H (multiple structures, scalar plus immediate); inst_gen.go + arm64sveenc.s"},
	{Name: "ZST3Q", Summary: "Store 3 scalable vector registers, scalar base with a VL-scaled immediate",
		Word: 0xe4800000, Form: ExtFormSveStore, SveMode: ExtMemScalVLStruct, SveShift: 4, Arr: ExtArrQ, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: ST3Q (scalar plus immediate, consecutive registers) as ZST3Q; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p1_SME2p1_INSN st3q"},
	{Name: "ZST3W", Summary: "Store 3 scalable vector registers, scalar base with a VL-scaled immediate",
		Word: 0xe550e000, Form: ExtFormSveStore, SveMode: ExtMemScalVLStruct, SveShift: 2, Arr: ExtArrS, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: ZST3W (multiple structures, scalar plus immediate); inst_gen.go + arm64sveenc.s"},
	{Name: "ZST4B", Summary: "Store 4 scalable vector registers, scalar base with a VL-scaled immediate",
		Word: 0xe470e000, Form: ExtFormSveStore, SveMode: ExtMemScalVLStruct, SveShift: 0, Arr: ExtArrB, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: ZST4B (multiple structures, scalar plus immediate); inst_gen.go + arm64sveenc.s"},
	{Name: "ZST4D", Summary: "Store 4 scalable vector registers, scalar base with a VL-scaled immediate",
		Word: 0xe5f0e000, Form: ExtFormSveStore, SveMode: ExtMemScalVLStruct, SveShift: 3, Arr: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: ZST4D (multiple structures, scalar plus immediate); inst_gen.go + arm64sveenc.s"},
	{Name: "ZST4H", Summary: "Store 4 scalable vector registers, scalar base with a VL-scaled immediate",
		Word: 0xe4f0e000, Form: ExtFormSveStore, SveMode: ExtMemScalVLStruct, SveShift: 1, Arr: ExtArrH, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: ZST4H (multiple structures, scalar plus immediate); inst_gen.go + arm64sveenc.s"},
	{Name: "ZST4Q", Summary: "Store 4 scalable vector registers, scalar base with a VL-scaled immediate",
		Word: 0xe4c00000, Form: ExtFormSveStore, SveMode: ExtMemScalVLStruct, SveShift: 4, Arr: ExtArrQ, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: ST4Q (scalar plus immediate, consecutive registers) as ZST4Q; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p1_SME2p1_INSN st4q"},
	{Name: "ZST4W", Summary: "Store 4 scalable vector registers, scalar base with a VL-scaled immediate",
		Word: 0xe570e000, Form: ExtFormSveStore, SveMode: ExtMemScalVLStruct, SveShift: 2, Arr: ExtArrS, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: ZST4W (multiple structures, scalar plus immediate); inst_gen.go + arm64sveenc.s"},

	// --- the non-faulting first-fault loads ----------------------------------
	//
	// The LDNF1 family: gather-loads that never fault, first-fault semantics
	// without touching the FFR, over the scalar-plus-immediate MUL VL mode
	// alone, the only addressing mode the toolchain's table carries for
	// them.  The offset-index arrangement rides Arr locked per row, the
	// imm4 counting signed vector lengths like the VL-scaled gathers above.
	// Provenance as above: the toolchain encoding table and its generated
	// corpus, both produced from Arm's official ISA description, and the
	// golden test pins every corpus line byte for byte.
	{Name: "ZLDNF1B", Summary: "Non-faulting gather-load bytes, .B index",
		Word: 0xa410a000, Form: ExtFormSveLoad, SveMode: ExtMemScalVL, SveShift: 0, Arr: ExtArrB, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: LDNF1B (scalar plus immediate, MUL VL); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLDNF1B", Summary: "Non-faulting gather-load bytes, .H index",
		Word: 0xa430a000, Form: ExtFormSveLoad, SveMode: ExtMemScalVL, SveShift: 0, Arr: ExtArrH, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: LDNF1B (scalar plus immediate, MUL VL); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLDNF1B", Summary: "Non-faulting gather-load bytes, .S index",
		Word: 0xa450a000, Form: ExtFormSveLoad, SveMode: ExtMemScalVL, SveShift: 0, Arr: ExtArrS, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: LDNF1B (scalar plus immediate, MUL VL); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLDNF1B", Summary: "Non-faulting gather-load bytes, .D index",
		Word: 0xa470a000, Form: ExtFormSveLoad, SveMode: ExtMemScalVL, SveShift: 0, Arr: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: LDNF1B (scalar plus immediate, MUL VL); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLDNF1D", Summary: "Non-faulting gather-load doublewords, .D index",
		Word: 0xa5f0a000, Form: ExtFormSveLoad, SveMode: ExtMemScalVL, SveShift: 3, Arr: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: LDNF1D (scalar plus immediate, MUL VL); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLDNF1H", Summary: "Non-faulting gather-load halfwords, .H index",
		Word: 0xa4b0a000, Form: ExtFormSveLoad, SveMode: ExtMemScalVL, SveShift: 1, Arr: ExtArrH, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: LDNF1H (scalar plus immediate, MUL VL); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLDNF1H", Summary: "Non-faulting gather-load halfwords, .S index",
		Word: 0xa4d0a000, Form: ExtFormSveLoad, SveMode: ExtMemScalVL, SveShift: 1, Arr: ExtArrS, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: LDNF1H (scalar plus immediate, MUL VL); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLDNF1H", Summary: "Non-faulting gather-load halfwords, .D index",
		Word: 0xa4f0a000, Form: ExtFormSveLoad, SveMode: ExtMemScalVL, SveShift: 1, Arr: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: LDNF1H (scalar plus immediate, MUL VL); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLDNF1SB", Summary: "Non-faulting gather-load sign-extended bytes, .H index",
		Word: 0xa5d0a000, Form: ExtFormSveLoad, SveMode: ExtMemScalVL, SveShift: 0, Arr: ExtArrH, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: LDNF1SB (scalar plus immediate, MUL VL); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLDNF1SB", Summary: "Non-faulting gather-load sign-extended bytes, .S index",
		Word: 0xa5b0a000, Form: ExtFormSveLoad, SveMode: ExtMemScalVL, SveShift: 0, Arr: ExtArrS, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: LDNF1SB (scalar plus immediate, MUL VL); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLDNF1SB", Summary: "Non-faulting gather-load sign-extended bytes, .D index",
		Word: 0xa590a000, Form: ExtFormSveLoad, SveMode: ExtMemScalVL, SveShift: 0, Arr: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: LDNF1SB (scalar plus immediate, MUL VL); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLDNF1SH", Summary: "Non-faulting gather-load sign-extended halfwords, .S index",
		Word: 0xa530a000, Form: ExtFormSveLoad, SveMode: ExtMemScalVL, SveShift: 1, Arr: ExtArrS, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: LDNF1SH (scalar plus immediate, MUL VL); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLDNF1SH", Summary: "Non-faulting gather-load sign-extended halfwords, .D index",
		Word: 0xa510a000, Form: ExtFormSveLoad, SveMode: ExtMemScalVL, SveShift: 1, Arr: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: LDNF1SH (scalar plus immediate, MUL VL); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLDNF1SW", Summary: "Non-faulting gather-load sign-extended words, .D index",
		Word: 0xa490a000, Form: ExtFormSveLoad, SveMode: ExtMemScalVL, SveShift: 2, Arr: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: LDNF1SW (scalar plus immediate, MUL VL); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLDNF1W", Summary: "Non-faulting gather-load words, .S index",
		Word: 0xa550a000, Form: ExtFormSveLoad, SveMode: ExtMemScalVL, SveShift: 2, Arr: ExtArrS, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: LDNF1W (scalar plus immediate, MUL VL); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLDNF1W", Summary: "Non-faulting gather-load words, .D index",
		Word: 0xa570a000, Form: ExtFormSveLoad, SveMode: ExtMemScalVL, SveShift: 2, Arr: ExtArrD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: LDNF1W (scalar plus immediate, MUL VL); inst_gen.go + arm64sveenc.s"},

	// --- the immediate shifts of the LSL family ------------------------------
	//
	// The shift-by-immediate members the shift families had not carried:
	// the predicated LSL, LSR and the rounding right shifts SRSR and URSR,
	// the unpredicated LSL and LSR immediates, and the insert-shift SLI.
	// The predicated rows share the destructive layout of the SQSHL class
	// (C = esize + amount left, 2 x esize - amount right), the unpredicated
	// rows the three-vector layout of the SRI class with C = esize + amount
	// for the left shifts.  Provenance as above: the toolchain encoding
	// table and its generated corpus, both produced from Arm's official ISA
	// description, and the golden test pins every corpus line byte for
	// byte.
	{Name: "ZLSL", Summary: "Logical shift left by immediate, over a governing predicate",
		Word: 0x04038000, Form: ExtFormShiftImmPred, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: LSL (immediate, predicated); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLSL", Summary: "Logical shift left by immediate, unpredicated",
		Word: 0x04209c00, Form: ExtFormShiftImmLeft, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: LSL (immediate, unpredicated) as ZLSL; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN lsl"},
	{Name: "ZLSR", Summary: "Logical shift right by immediate, over a governing predicate",
		Word: 0x04018000, Form: ExtFormShiftImmPredRight, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: LSR (immediate, predicated); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLSR", Summary: "Logical shift right by immediate, unpredicated",
		Word: 0x04209400, Form: ExtFormShiftImmSame, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: LSR (immediate, unpredicated) as ZLSR; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN lsr"},
	{Name: "ZSLI", Summary: "Shift left and insert by immediate",
		Word: 0x4500f400, Form: ExtFormShiftImmLeft, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: SLI (immediate); inst_gen.go + arm64sveenc.s"},
	{Name: "ZSRSHR", Summary: "Signed rounding shift right by immediate, over a governing predicate",
		Word: 0x040c8000, Form: ExtFormShiftImmPredRight, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: SRSR (immediate, predicated); inst_gen.go + arm64sveenc.s"},
	{Name: "ZURSHR", Summary: "Unsigned rounding shift right by immediate, over a governing predicate",
		Word: 0x040d8000, Form: ExtFormShiftImmPredRight, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: URSR (immediate, predicated); inst_gen.go + arm64sveenc.s"},

	// --- the SVE whole-vector register spills ---------------------------------
	//
	// ZLDR and ZSTR move one whole vector register through a scalar base the
	// VL-scaled nine-bit multiplier of the predicate spills also addresses,
	// the same imm9 split PLDR and PSTR carry.  The vector rides the bare
	// destination slot; the corpus pins the VL*-2 load through RSP and the
	// VL*-1 store, the toolchain's encoding table the multiplier range.
	{Name: "ZLDR", Summary: "Load one whole vector register from a VL-scaled scalar base",
		Word: 0x85804000, Form: ExtFormVecSpillLoad, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: LDR (vector, MUL VL); inst_gen.go + arm64sveenc.s"},
	{Name: "ZSTR", Summary: "Store one whole vector register to a VL-scaled scalar base",
		Word: 0xe5804000, Form: ExtFormVecSpillStore, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J: STR (vector, MUL VL); inst_gen.go + arm64sveenc.s"},
	// --- the SVE2.2 predicated multi-vector loads and stores ----------------
	//
	// The PN family: a predicate-as-counter governs the gather into and the
	// scatter out of two or four consecutive vector registers, over the two
	// addressing shapes the corpus pins, two general registers and a
	// VL-scaled scalar base.  Every row is one arm64sveenc.s line of the
	// block at the file's tail, and the want words there pin the fields:
	// the base in the second-source slot, the offset or multiplier in the
	// first, the counter in the narrow field at bits 13..10 and the first
	// register divided by the list length in the destination slot.

	{Name: "ZLD1B", Summary: "Gather-load bytes into two registers, a counter predicate governing",
		Word: 0xa0000000, Form: ExtFormSveLoadMulti, SveMode: ExtMemPair, SveShift: 0, Arr: ExtArrB, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J SVE2.1: LD1B (multi-vector, two registers); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD1B", Summary: "Gather-load bytes into four registers, a counter predicate governing",
		Word: 0xa0008000, Form: ExtFormSveLoadMulti, SveMode: ExtMemPair, SveShift: 0, Arr: ExtArrB, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J SVE2.1: LD1B (multi-vector, four registers); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD1B", Summary: "Gather-load bytes into two registers from a VL-scaled base, a counter predicate governing",
		Word: 0xa0400000, Form: ExtFormSveLoadMulti, SveMode: ExtMemScalVLMulti, SveShift: 1, Arr: ExtArrB, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J SVE2.1: LD1B (multi-vector, VL-scaled, two registers); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD1B", Summary: "Gather-load bytes into four registers from a VL-scaled base, a counter predicate governing",
		Word: 0xa0408000, Form: ExtFormSveLoadMulti, SveMode: ExtMemScalVLMulti, SveShift: 2, Arr: ExtArrB, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J SVE2.1: LD1B (multi-vector, VL-scaled, four registers); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD1H", Summary: "Gather-load halfwords into two registers, a counter predicate governing",
		Word: 0xa0002000, Form: ExtFormSveLoadMulti, SveMode: ExtMemPair, SveShift: 1, Arr: ExtArrH, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J SVE2.1: LD1H (multi-vector, two registers); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD1H", Summary: "Gather-load halfwords into four registers, a counter predicate governing",
		Word: 0xa000a000, Form: ExtFormSveLoadMulti, SveMode: ExtMemPair, SveShift: 1, Arr: ExtArrH, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J SVE2.1: LD1H (multi-vector, four registers); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD1H", Summary: "Gather-load halfwords into two registers from a VL-scaled base, a counter predicate governing",
		Word: 0xa0402000, Form: ExtFormSveLoadMulti, SveMode: ExtMemScalVLMulti, SveShift: 1, Arr: ExtArrH, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J SVE2.1: LD1H (multi-vector, VL-scaled, two registers); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD1H", Summary: "Gather-load halfwords into four registers from a VL-scaled base, a counter predicate governing",
		Word: 0xa040a000, Form: ExtFormSveLoadMulti, SveMode: ExtMemScalVLMulti, SveShift: 2, Arr: ExtArrH, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J SVE2.1: LD1H (multi-vector, VL-scaled, four registers); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD1W", Summary: "Gather-load words into two registers, a counter predicate governing",
		Word: 0xa0004000, Form: ExtFormSveLoadMulti, SveMode: ExtMemPair, SveShift: 2, Arr: ExtArrS, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J SVE2.1: LD1W (multi-vector, two registers); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD1W", Summary: "Gather-load words into four registers, a counter predicate governing",
		Word: 0xa000c000, Form: ExtFormSveLoadMulti, SveMode: ExtMemPair, SveShift: 2, Arr: ExtArrS, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J SVE2.1: LD1W (multi-vector, four registers); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD1W", Summary: "Gather-load words into two registers from a VL-scaled base, a counter predicate governing",
		Word: 0xa0404000, Form: ExtFormSveLoadMulti, SveMode: ExtMemScalVLMulti, SveShift: 1, Arr: ExtArrS, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J SVE2.1: LD1W (multi-vector, VL-scaled, two registers); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD1W", Summary: "Gather-load words into four registers from a VL-scaled base, a counter predicate governing",
		Word: 0xa040c000, Form: ExtFormSveLoadMulti, SveMode: ExtMemScalVLMulti, SveShift: 2, Arr: ExtArrS, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J SVE2.1: LD1W (multi-vector, VL-scaled, four registers); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD1D", Summary: "Gather-load doublewords into two registers, a counter predicate governing",
		Word: 0xa0006000, Form: ExtFormSveLoadMulti, SveMode: ExtMemPair, SveShift: 3, Arr: ExtArrD, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J SVE2.1: LD1D (multi-vector, two registers); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD1D", Summary: "Gather-load doublewords into four registers, a counter predicate governing",
		Word: 0xa000e000, Form: ExtFormSveLoadMulti, SveMode: ExtMemPair, SveShift: 3, Arr: ExtArrD, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J SVE2.1: LD1D (multi-vector, four registers); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD1D", Summary: "Gather-load doublewords into two registers from a VL-scaled base, a counter predicate governing",
		Word: 0xa0406000, Form: ExtFormSveLoadMulti, SveMode: ExtMemScalVLMulti, SveShift: 1, Arr: ExtArrD, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J SVE2.1: LD1D (multi-vector, VL-scaled, two registers); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLD1D", Summary: "Gather-load doublewords into four registers from a VL-scaled base, a counter predicate governing",
		Word: 0xa040e000, Form: ExtFormSveLoadMulti, SveMode: ExtMemScalVLMulti, SveShift: 2, Arr: ExtArrD, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J SVE2.1: LD1D (multi-vector, VL-scaled, four registers); inst_gen.go + arm64sveenc.s"},
	{Name: "ZST1B", Summary: "Scatter-store bytes from two registers, a counter predicate governing",
		Word: 0xa0200000, Form: ExtFormSveStoreMulti, SveMode: ExtMemPair, SveShift: 0, Arr: ExtArrB, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J SVE2.1: ST1B (multi-vector, two registers); inst_gen.go + arm64sveenc.s"},
	{Name: "ZST1B", Summary: "Scatter-store bytes from four registers, a counter predicate governing",
		Word: 0xa0208000, Form: ExtFormSveStoreMulti, SveMode: ExtMemPair, SveShift: 0, Arr: ExtArrB, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J SVE2.1: ST1B (multi-vector, four registers); inst_gen.go + arm64sveenc.s"},
	{Name: "ZST1B", Summary: "Scatter-store bytes from two registers to a VL-scaled base, a counter predicate governing",
		Word: 0xa0600000, Form: ExtFormSveStoreMulti, SveMode: ExtMemScalVLMulti, SveShift: 1, Arr: ExtArrB, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J SVE2.1: ST1B (multi-vector, VL-scaled, two registers); inst_gen.go + arm64sveenc.s"},
	{Name: "ZST1B", Summary: "Scatter-store bytes from four registers to a VL-scaled base, a counter predicate governing",
		Word: 0xa0608000, Form: ExtFormSveStoreMulti, SveMode: ExtMemScalVLMulti, SveShift: 2, Arr: ExtArrB, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J SVE2.1: ST1B (multi-vector, VL-scaled, four registers); inst_gen.go + arm64sveenc.s"},
	{Name: "ZST1H", Summary: "Scatter-store halfwords from two registers, a counter predicate governing",
		Word: 0xa0202000, Form: ExtFormSveStoreMulti, SveMode: ExtMemPair, SveShift: 1, Arr: ExtArrH, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J SVE2.1: ST1H (multi-vector, two registers); inst_gen.go + arm64sveenc.s"},
	{Name: "ZST1H", Summary: "Scatter-store halfwords from four registers, a counter predicate governing",
		Word: 0xa020a000, Form: ExtFormSveStoreMulti, SveMode: ExtMemPair, SveShift: 1, Arr: ExtArrH, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J SVE2.1: ST1H (multi-vector, four registers); inst_gen.go + arm64sveenc.s"},
	{Name: "ZST1H", Summary: "Scatter-store halfwords from two registers to a VL-scaled base, a counter predicate governing",
		Word: 0xa0602000, Form: ExtFormSveStoreMulti, SveMode: ExtMemScalVLMulti, SveShift: 1, Arr: ExtArrH, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J SVE2.1: ST1H (multi-vector, VL-scaled, two registers); inst_gen.go + arm64sveenc.s"},
	{Name: "ZST1H", Summary: "Scatter-store halfwords from four registers to a VL-scaled base, a counter predicate governing",
		Word: 0xa060a000, Form: ExtFormSveStoreMulti, SveMode: ExtMemScalVLMulti, SveShift: 2, Arr: ExtArrH, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J SVE2.1: ST1H (multi-vector, VL-scaled, four registers); inst_gen.go + arm64sveenc.s"},
	{Name: "ZST1W", Summary: "Scatter-store words from two registers, a counter predicate governing",
		Word: 0xa0204000, Form: ExtFormSveStoreMulti, SveMode: ExtMemPair, SveShift: 2, Arr: ExtArrS, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J SVE2.1: ST1W (multi-vector, two registers); inst_gen.go + arm64sveenc.s"},
	{Name: "ZST1W", Summary: "Scatter-store words from four registers, a counter predicate governing",
		Word: 0xa020c000, Form: ExtFormSveStoreMulti, SveMode: ExtMemPair, SveShift: 2, Arr: ExtArrS, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J SVE2.1: ST1W (multi-vector, four registers); inst_gen.go + arm64sveenc.s"},
	{Name: "ZST1W", Summary: "Scatter-store words from two registers to a VL-scaled base, a counter predicate governing",
		Word: 0xa0604000, Form: ExtFormSveStoreMulti, SveMode: ExtMemScalVLMulti, SveShift: 1, Arr: ExtArrS, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J SVE2.1: ST1W (multi-vector, VL-scaled, two registers); inst_gen.go + arm64sveenc.s"},
	{Name: "ZST1W", Summary: "Scatter-store words from four registers to a VL-scaled base, a counter predicate governing",
		Word: 0xa060c000, Form: ExtFormSveStoreMulti, SveMode: ExtMemScalVLMulti, SveShift: 2, Arr: ExtArrS, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J SVE2.1: ST1W (multi-vector, VL-scaled, four registers); inst_gen.go + arm64sveenc.s"},
	{Name: "ZST1D", Summary: "Scatter-store doublewords from two registers, a counter predicate governing",
		Word: 0xa0206000, Form: ExtFormSveStoreMulti, SveMode: ExtMemPair, SveShift: 3, Arr: ExtArrD, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J SVE2.1: ST1D (multi-vector, two registers); inst_gen.go + arm64sveenc.s"},
	{Name: "ZST1D", Summary: "Scatter-store doublewords from four registers, a counter predicate governing",
		Word: 0xa020e000, Form: ExtFormSveStoreMulti, SveMode: ExtMemPair, SveShift: 3, Arr: ExtArrD, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J SVE2.1: ST1D (multi-vector, four registers); inst_gen.go + arm64sveenc.s"},
	{Name: "ZST1D", Summary: "Scatter-store doublewords from two registers to a VL-scaled base, a counter predicate governing",
		Word: 0xa0606000, Form: ExtFormSveStoreMulti, SveMode: ExtMemScalVLMulti, SveShift: 1, Arr: ExtArrD, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J SVE2.1: ST1D (multi-vector, VL-scaled, two registers); inst_gen.go + arm64sveenc.s"},
	{Name: "ZST1D", Summary: "Scatter-store doublewords from four registers to a VL-scaled base, a counter predicate governing",
		Word: 0xa060e000, Form: ExtFormSveStoreMulti, SveMode: ExtMemScalVLMulti, SveShift: 2, Arr: ExtArrD, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J SVE2.1: ST1D (multi-vector, VL-scaled, four registers); inst_gen.go + arm64sveenc.s"},

	// --- the SVE2.2 address, table and splice wall --------------------------
	//
	// ZADR computes a vector of addresses from a vector base and a vector
	// offset; ZLUTI and ZTBL read elements out of one or two table
	// registers; ZSPLICE condenses two sources into one destination over a
	// select predicate, in the read-back shape and over a register pair;
	// the multi-vector AES rounds key themselves with one indexed quadword.
	// Every row is one arm64sveenc.s line whose comment bytes pin the word,
	// with the toolchain's encoding table agreeing field for field.

	{Name: "ZADR", Summary: "Address of a doubleword base plus an SXTW-extended doubleword offset",
		Word: 0x0420a000, Form: ExtFormZAdr, Arr: ExtArrD, ZAdrExt: 2, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: ADR (unpacked 32-bit signed offsets) as ZADR; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN adr"},
	{Name: "ZADR", Summary: "Address of a doubleword base plus a UXTW-extended doubleword offset",
		Word: 0x0460a000, Form: ExtFormZAdr, Arr: ExtArrD, ZAdrExt: 1, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: ADR (unpacked 32-bit unsigned offsets) as ZADR; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN adr"},
	{Name: "ZADR", Summary: "Address of a vector base plus a vector offset",
		Word: 0x04a0a000, Form: ExtFormZAdr, ZAdrExt: 0, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: ADR (packed offsets) as ZADR; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN adr"},
	{Name: "ZLUTI2", Summary: "Look up two bits per element in a byte table",
		Word: 0x4520b000, Form: ExtFormZLuti, Arr: ExtArrB, Feature: ExtFeatureSVE2p2,
		Ref: "ARM DDI 0487J SVE2.2 (FEAT_LUT): LUTI2 (bytes); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLUTI2", Summary: "Look up two bits per element in a halfword table",
		Word: 0x4520a800, Form: ExtFormZLuti, Arr: ExtArrH, Feature: ExtFeatureSVE2p2,
		Ref: "ARM DDI 0487J SVE2.2 (FEAT_LUT): LUTI2 (halfwords); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLUTI4", Summary: "Look up four bits per element in a byte table",
		Word: 0x4560a400, Form: ExtFormZLuti, Arr: ExtArrB, Feature: ExtFeatureSVE2p2,
		Ref: "ARM DDI 0487J SVE2.2 (FEAT_LUT): LUTI4 (bytes); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLUTI4", Summary: "Look up four bits per element in a halfword table pair",
		Word: 0x4520b400, Form: ExtFormZLuti, Arr: ExtArrH, Feature: ExtFeatureSVE2p2,
		Ref: "ARM DDI 0487J SVE2.2 (FEAT_LUT): LUTI4 (halfword pair); inst_gen.go + arm64sveenc.s"},
	{Name: "ZLUTI4", Summary: "Look up four bits per element in a halfword table",
		Word: 0x4520bc00, Form: ExtFormZLuti, Arr: ExtArrH, Feature: ExtFeatureSVE2p2,
		Ref: "ARM DDI 0487J SVE2.2 (FEAT_LUT): LUTI4 (halfwords); inst_gen.go + arm64sveenc.s"},
	// The SVE2.3 look-up: the 16-bit LUTI6 page (binutils-gdb 2.46.1 row
	// 7896) takes the pair table of the halfword LUTI4 pair and the byte
	// LUTI4's one-bit index slot together: six index bits per element,
	// the i1 field at bit 23 picking which segment of the source supplies
	// the packed indices, the page's range 0..1.  The table base rides
	// the five bits at 9..5 raw, <Zn2> being "Zn plus 1 modulo 32", so no
	// even-base alignment is imposed, exactly as the LUTI4 pair row.
	{Name: "ZLUTI6", Summary: "Look up six bits per element in a halfword table pair",
		Word: 0x4560ac00, Form: ExtFormZLuti, Arr: ExtArrH, Feature: ExtFeatureSVE2p3,
		Ref: "ARM DDI 111108 (2026-09): LUTI6 (16-bit), lookup table read with 6-bit indices, pair table, i1 at bit 23 range 0..1; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p3_SME2p3_INSN luti6, SVE_Zm1_23_INDEX F_OD(2)"},
	{Name: "ZTBL", Summary: "Extract four bytes per element from a one-register table",
		Word: 0x05203000, Form: ExtFormZTbl, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: TBL (one register) as ZTBL; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN tbl"},
	{Name: "ZTBL", Summary: "Extract four bytes per element from a two-register table",
		Word: 0x05202800, Form: ExtFormZTbl, Size: extSizeBHSD, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: TBL (two registers) as ZTBL; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2_INSN tbl"},
	{Name: "ZTBLQ", Summary: "Extract a quadword per element from a one-register table",
		Word: 0x4400f800, Form: ExtFormZTbl, Size: extSizeBHSD, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J SVE2.1: TBLQ; inst_gen.go + arm64sveenc.s"},
	{Name: "ZSPLICE", Summary: "Splice the active elements of two sources, destination read back",
		Word: 0x052c8000, Form: ExtFormZSpliceRead, Size: extSizeBHSD, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J SVE: SPLICE (predicated); inst_gen.go + arm64sveenc.s"},
	{Name: "ZSPLICE", Summary: "Splice a register pair into one destination over a select predicate",
		Word: 0x052d8000, Form: ExtFormZSpliceList, Size: extSizeBHSD, Feature: ExtFeatureSVE2,
		Ref: "ARM DDI 0487J SVE2: SPLICE (register pair); inst_gen.go + arm64sveenc.s"},
	{Name: "ZAESD", Summary: "AES decryption round over a two-register group, one indexed quadword key",
		Word: 0x4522ec00, Form: ExtFormZAesMulti, Arr: ExtArrB, Feature: ExtFeatureSVEAES2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: AESD (multi-vector, two registers); binutils-gdb 2.46.1 aarch64-tbl.h: SVE_AES2_INSN aesd"},
	{Name: "ZAESD", Summary: "AES decryption round over a four-register group, one indexed quadword key",
		Word: 0x4526ec00, Form: ExtFormZAesMulti, Arr: ExtArrB, Feature: ExtFeatureSVEAES2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: AESD (multi-vector, four registers); binutils-gdb 2.46.1 aarch64-tbl.h: SVE_AES2_INSN aesd"},
	{Name: "ZAESDIMC", Summary: "AES decryption round and inverse mix columns over a two-register group",
		Word: 0x4523ec00, Form: ExtFormZAesMulti, Arr: ExtArrB, Feature: ExtFeatureSVEAES2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: AESDIMC (multi-vector, two registers); binutils-gdb 2.46.1 aarch64-tbl.h: SVE_AES2_INSN aesdimc"},
	{Name: "ZAESDIMC", Summary: "AES decryption round and inverse mix columns over a four-register group",
		Word: 0x4527ec00, Form: ExtFormZAesMulti, Arr: ExtArrB, Feature: ExtFeatureSVEAES2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: AESDIMC (multi-vector, four registers); binutils-gdb 2.46.1 aarch64-tbl.h: SVE_AES2_INSN aesdimc"},
	{Name: "ZAESE", Summary: "AES encryption round over a two-register group, one indexed quadword key",
		Word: 0x4522e800, Form: ExtFormZAesMulti, Arr: ExtArrB, Feature: ExtFeatureSVEAES2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: AESE (multi-vector, two registers); binutils-gdb 2.46.1 aarch64-tbl.h: SVE_AES2_INSN aese"},
	{Name: "ZAESE", Summary: "AES encryption round over a four-register group, one indexed quadword key",
		Word: 0x4526e800, Form: ExtFormZAesMulti, Arr: ExtArrB, Feature: ExtFeatureSVEAES2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: AESE (multi-vector, four registers); binutils-gdb 2.46.1 aarch64-tbl.h: SVE_AES2_INSN aese"},
	{Name: "ZAESEMC", Summary: "AES encryption round and mix columns over a two-register group",
		Word: 0x4523e800, Form: ExtFormZAesMulti, Arr: ExtArrB, Feature: ExtFeatureSVEAES2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: AESEMC (multi-vector, two registers); binutils-gdb 2.46.1 aarch64-tbl.h: SVE_AES2_INSN aesemc"},
	{Name: "ZAESEMC", Summary: "AES encryption round and mix columns over a four-register group",
		Word: 0x4527e800, Form: ExtFormZAesMulti, Arr: ExtArrB, Feature: ExtFeatureSVEAES2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: AESEMC (multi-vector, four registers); binutils-gdb 2.46.1 aarch64-tbl.h: SVE_AES2_INSN aesemc"},

	// --- the polynomial multiplies over a register pair ------------------------
	//
	// ZPMULL and ZPMLAL widen the SVE2 polynomial core onto a two-register
	// destination group: two .D sources, the pair addressed by its even-
	// aligned first register, one row bit separating the plain multiply from
	// the accumulating PMLAL.  The gate is the same one the multi-vector AES
	// rounds ride: binutils-gdb 2.46.1 lays both words under SVE_AES2_INSN.
	// The corpus pins both corpus lines byte for byte; the toolchain's
	// encoding table pins the pair alignment the odd-start spelling refuses.
	{Name: "ZPMLAL", Summary: "Polynomial multiply-add long over an even-aligned register pair",
		Word: 0x4520fc00, Form: ExtFormZPairMul, Arr: ExtArrD, Arr2: ExtArrQ, Feature: ExtFeatureSVEAES2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: PMLAL (two-register operand list); binutils-gdb 2.46.1 aarch64-tbl.h: SVE_AES2_INSN pmlal"},
	{Name: "ZPMULL", Summary: "Polynomial multiply long over an even-aligned register pair",
		Word: 0x4520f800, Form: ExtFormZPairMul, Arr: ExtArrD, Arr2: ExtArrQ, Feature: ExtFeatureSVEAES2,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: PMULL (two-register operand list); binutils-gdb 2.46.1 aarch64-tbl.h: SVE_AES2_INSN pmull"},

	// --- the SVE2.2 singletons: the indexed PMOV, the VLx2 count, the
	// predicate spills -------------------------------------------------------
	//
	// The indexed predicate moves exchange one slice of a vector and a
	// whole predicate; the VLx2 count sums a counter predicate's active
	// elements over two vector lengths; PLDR and PSTR spill one predicate
	// through a VL-scaled scalar base.  The corpus pins the .S index in both
	// directions and the VLx2, VL*-2 and VL*-1 spellings; the toolchain's
	// encoding table pins the .H and .D index splits and the spill's
	// nine-bit multiplier range.

	{Name: "ZPMOV", Summary: "Move a predicate into one halfword slice of a vector",
		Word: 0x052c3800, Form: ExtFormPMovIndexed, Arr: ExtArrH, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: PMOV (indexed) as ZPMOV; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p1_SME2p1_INSN pmov"},
	{Name: "ZPMOV", Summary: "Move a predicate into one word slice of a vector",
		Word: 0x05683800, Form: ExtFormPMovIndexed, Arr: ExtArrS, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: PMOV (indexed) as ZPMOV; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p1_SME2p1_INSN pmov"},
	{Name: "ZPMOV", Summary: "Move a predicate into one doubleword slice of a vector",
		Word: 0x05a83800, Form: ExtFormPMovIndexed, Arr: ExtArrD, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: PMOV (indexed) as ZPMOV; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p1_SME2p1_INSN pmov"},
	{Name: "ZPMOV", Summary: "Move one halfword slice of a vector into a predicate",
		Word: 0x052d3800, Form: ExtFormPMovIndexed, Arr: ExtArrH, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: PMOV (indexed) as ZPMOV; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p1_SME2p1_INSN pmov"},
	{Name: "ZPMOV", Summary: "Move one word slice of a vector into a predicate",
		Word: 0x05693800, Form: ExtFormPMovIndexed, Arr: ExtArrS, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: PMOV (indexed) as ZPMOV; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p1_SME2p1_INSN pmov"},
	{Name: "ZPMOV", Summary: "Move one doubleword slice of a vector into a predicate",
		Word: 0x05a93800, Form: ExtFormPMovIndexed, Arr: ExtArrD, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: PMOV (indexed) as ZPMOV; binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p1_SME2p1_INSN pmov"},
	{Name: "PCNTP", Summary: "Count the active elements of a counter predicate over two vector lengths",
		Word: 0x25208200, Form: ExtFormCountPnVL, Size: extSizeBHSD, Feature: ExtFeatureSVE2p1,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: CNTP (VLx2); binutils-gdb 2.46.1 aarch64-tbl.h: SVE2p1_SME2_INSN cntp"},
	{Name: "PLDR", Summary: "Load one predicate from a VL-scaled scalar base",
		Word: 0x85800000, Form: ExtFormPredSpillLoad, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: LDR (predicate) as PLDR; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN ldr, SVE_ADDR_RI_S9xVL"},
	{Name: "PSTR", Summary: "Store one predicate to a VL-scaled scalar base",
		Word: 0xe5800000, Form: ExtFormPredSpillStore, Feature: ExtFeatureSVE,
		Ref: "ARM DDI 0487J, C8.2 SVE instruction descriptions: STR (predicate) as PSTR; binutils-gdb 2.46.1 aarch64-tbl.h: _SVE_INSN str, SVE_ADDR_RI_S9xVL"},
}

// Extensions returns the extended-instruction layer registered for a, outside
// the generated tables.  An architecture whose extended layer is not built
// yet returns nothing: the mechanism is ordinary code, not a build tag, and
// it simply offers no instruction where none is registered.
func Extensions(a Arch) []ExtInstr {
	switch a {
	case AMD64:
		return amd64Extensions
	case ARM64:
		return arm64Extensions
	default:
		return nil
	}
}
