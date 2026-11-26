// Copyright (c) 2026 Petr Balvín <opensource@petrbalvin.org> (https://petrbalvin.org)
// SPDX-License-Identifier: BSD-3-Clause

package arch

import "fmt"

func buildRISCV() *Table {
	return newTable(RISCV, riscvRegisters(), relaxCounts(mergedInstrs(riscvSummaries(), commonGeneratedInstrs, riscvGeneratedInstrs, riscvAliases(), riscvHalfFloat(), riscvCache(), riscvVectorCrypto(), riscvScalarCrypto(), riscvCrossPermute(), riscvZfa(), riscvZacas(), riscvZabha(), riscvZcb(), riscvZcbArith(), riscvZfbfmin(), riscvZimop(), riscvZcmop(), riscvZicfilp(), riscvAtomicOrder(), riscvRounding(), riscvFpMoveAlias())))
}

// riscvFpMoveAlias is the single FP bit-move alias the encoder carries over
// and above the toolchain's table: FMVFS is the fmv.s.x spelling of the
// word the toolchain names FMVWX (fmv.w.x), measured byte-identical to
// binutils 2.45's fmv.s.x word (f0050053) on 2026-10-28.  The toolchain
// knows FMVSX and FMVXS but not this one, so the name joins as a measured
// superset rather than beside its generated siblings.
func riscvFpMoveAlias() []string {
	return []string{"FMVFS"}
}

func riscvSummaries() map[string]Instr { return toMap(riscvCurated()) }

// riscvAliases are the FP CSR pseudo-operations the assembler encodes as a
// documented superset of the Go toolchain: binutils 2.45 assembles the same
// expansions (the .I spellings are its fsflagsi/fsrmi), while go tool asm
// does not know the names.  They live in the table so vet's
// unknown-instruction rule sees them as first-class riscv64 instructions.
func riscvAliases() []string {
	return []string{
		"FRCSR", "FSCSR", "FRFLAGS", "FSFLAGS", "FSFLAGS.I",
		"FRRM", "FSRM", "FSRM.I", "FRFLAGS.I",
	}
}

// riscvHalfFloat is the Zfh scalar family the assembler encodes as a
// documented superset of the Go toolchain: binutils 2.45 assembles the same
// words under its fadd.h-style spellings, the parity test's golden bytes
// are its, while go tool asm refuses every name here.  The spellings are
// the decoder's own Plan 9 renders (golang.org/x/arch prints FADDH for
// fadd.h), so a disassembled half-float kernel re-assembles as it stands.
func riscvHalfFloat() []string {
	return []string{
		// Arithmetic, sign injection and the fused multiply-adds.
		"FADDH", "FSUBH", "FMULH", "FDIVH", "FSQRTH",
		"FMINH", "FMAXH", "FSGNJH", "FSGNJNH", "FSGNJXH",
		"FMADDH", "FMSUBH", "FNMSUBH", "FNMADDH",
		// Compare with an integer destination.
		"FEQH", "FLTH", "FLEH",
		// Half-precision loads and stores.
		"FLH", "FSH",
		// Conversions, classify and the bit moves.
		"FCVTWH", "FCVTWUH", "FCVTLH", "FCVTLUH",
		"FCVTHW", "FCVTHWU", "FCVTHL", "FCVTHLU",
		"FCVTSH", "FCVTHS", "FCVTDH", "FCVTHD",
		"FCLASSH", "FMVXH", "FMVHX",
	}
}

// riscvCache is the Zicbop/Zicbom/Zicboz cache-management and Zawrs
// reservation-wait family the assembler encodes as a documented superset
// of the Go toolchain: binutils 2.45 assembles the same words (its
// prefetch.i, cbo.clean and wrs.nto spellings), the parity test's golden
// bytes are its, and go tool asm refuses every name here.  The spellings
// are the decoder's own Plan 9 renders, so a disassembled cache-management
// kernel re-assembles as it stands.
func riscvCache() []string {
	return []string{
		"PREFETCHI", "PREFETCHR", "PREFETCHW",
		"CBOINVAL", "CBOCLEAN", "CBOFLUSH", "CBOZERO",
		"WRSNTO", "WRSSTO",
	}
}

// riscvVectorCrypto is the Zvk vector cipher family the assembler encodes
// as a documented superset of the Go toolchain: binutils 2.45 assembles the
// same words under the crypto volume's own major opcode (its vaesdf.vs,
// vaeskf1.vi and vsha2ch.vv spellings), the parity test's golden bytes are
// its, and go tool asm refuses every name here.  The spellings are the
// decoder's own Plan 9 renders, so a disassembled cipher kernel
// re-assembles as it stands.
func riscvVectorCrypto() []string {
	return []string{
		"VAESDFVV", "VAESDFVS", "VAESDMVV", "VAESDMVS",
		"VAESEFVV", "VAESEFVS", "VAESEMVV", "VAESEMVS", "VAESZVS",
		"VAESKF1VI", "VAESKF2VI",
		"VGMULVV", "VGHSHVV",
		"VSHA2CHVV", "VSHA2CLVV", "VSHA2MSVV",
		"VSM3CVI", "VSM3MEVV", "VSM4KVI", "VSM4RVV", "VSM4RVS",
	}
}

// riscvScalarCrypto is the Zk scalar cipher family the assembler encodes as
// a documented superset of the Go toolchain: binutils 2.45 assembles the
// same words (its aes64ds, sha256sig0, sm4ed and kin spellings are these
// very names upper-cased), the parity test's golden bytes are its, and go
// tool asm refuses every name here.  The rv64 set only: the SHA-512
// h/l/r spellings the specification reserves for rv32 stay out.
func riscvScalarCrypto() []string {
	return []string{
		"AES64DS", "AES64DSM", "AES64ES", "AES64ESM", "AES64IM",
		"AES64KS1I", "AES64KS2",
		"SHA256SIG0", "SHA256SIG1", "SHA256SUM0", "SHA256SUM1",
		"SHA512SIG0", "SHA512SIG1", "SHA512SUM0", "SHA512SUM1",
		"SM3P0", "SM3P1", "SM4ED", "SM4KS",
	}
}

// riscvRegisters builds the RISC-V register file: the numbered integer (X),
// floating-point (F) and vector (V) registers plus the standard ABI aliases.
func riscvRegisters() []Register {
	var regs []Register
	add := func(name string, class RegClass, desc string) {
		regs = append(regs, Register{Name: name, Class: class, Desc: desc})
	}
	for i := 0; i <= 31; i++ {
		add(fmt.Sprintf("X%d", i), GPR, "integer register")
	}
	for i := 0; i <= 31; i++ {
		add(fmt.Sprintf("F%d", i), Float, "floating-point register")
	}
	// Vector registers V0-V31, the RVV bank.  The toolchain parses every
	// name in it: measured go1.27.3, GOARCH=riscv64 go tool asm reads
	// MOV V0, X10 as "expected integer register in rs2 position but got
	// non-integer register V0", the bank named in the refusal itself, and
	// V32 stops at the map's edge with "illegal or missing addressing mode
	// for symbol V32".  gasm's resolver numbers the same range and nothing
	// past it (riscvBankVec and parseRegDigits, asm/riscv_encode.go), and
	// the RVV battery lays golden words across it (VADDVV V1, V2, V3 and
	// the V0-tied masked forms, asm/riscv_vecarith_test.go).  The class is
	// the architecture-neutral SIMD one the loong64 V and X banks already
	// carry, and no name here collides: the word V joins no pseudo-
	// register, no alias and no mnemonic on this architecture, neither the
	// register bank's bare V nor an instruction (the generated vector
	// mnemonics all name a family, VADDVV, never a bank slot).
	for i := 0; i <= 31; i++ {
		add(fmt.Sprintf("V%d", i), VecSIMD, "RVV vector register")
	}
	// Integer ABI aliases.  SP joins because the toolchain's own riscv64
	// register map (cmd/asm/internal/arch) binds "SP" to the real stack
	// register x2: measured go1.27.3, GOARCH=riscv64 go tool asm takes a
	// bare MOV SP, X10 exactly as it takes amd64's MOVQ SP, AX, and the
	// registry mirrors that verdict.  FP stays out on purpose.  The
	// toolchain's map binds "FP" to the Plan 9 frame pseudo on every
	// architecture (register["FP"] = RFP), its riscv64 alias bank spells
	// register 8 S0 and never FP, and a bare FP sentence refuses
	// ("illegal use of pseudo-register", measured go1.27.3).  gasm's
	// resolver still numbers a bare FP at its canonical register 8 as a
	// documented superset (asm/riscv_encode.go), the standing arm64's R29
	// alias already holds, but the editor resolves words, not positions:
	// registering the alias let the table shadow the pseudo-register hover
	// documentation (lsp/handlers.go consults the table before
	// arch.PseudoRegDesc) and duplicate the pseudo completion constant on
	// the frame grammar x+0(FP), the dominant spelling of the word here.
	// The lsp TestRISCVAbiAliasesAnswerRegistry and TestRISCVRegisters pin
	// both sides of that boundary; arch/loong64.go records the same
	// reasoning for its alias bank, where the toolchain refuses both words.
	for _, n := range []string{"ZERO", "RA", "SP", "GP", "TP", "LR", "TMP"} {
		add(n, GPR, "integer ABI alias")
	}
	for i := 0; i <= 6; i++ {
		add(fmt.Sprintf("T%d", i), GPR, "temporary")
	}
	for i := 0; i <= 11; i++ {
		add(fmt.Sprintf("S%d", i), GPR, "saved register")
	}
	for i := 0; i <= 7; i++ {
		add(fmt.Sprintf("A%d", i), GPR, "argument/result register")
	}
	// Floating-point ABI aliases.
	for i := 0; i <= 11; i++ {
		add(fmt.Sprintf("FT%d", i), Float, "FP temporary")
	}
	for i := 0; i <= 11; i++ {
		add(fmt.Sprintf("FS%d", i), Float, "FP saved register")
	}
	for i := 0; i <= 7; i++ {
		add(fmt.Sprintf("FA%d", i), Float, "FP argument/result register")
	}
	return regs
}

// riscvCurated is a hand-written subset of common RISC-V instructions carrying
// summaries.  The authoritative, complete set is riscvGeneratedInstrs.
func riscvCurated() []Instr {
	return []Instr{
		ic("ADD", "Integer add", 3, 3), ic("ADDI", "Add immediate", 3, 3),
		ic("ADDIW", "Add immediate (32-bit)", 3, 3), ic("ADDW", "Add (32-bit)", 3, 3),
		ic("SUB", "Integer subtract", 3, 3), ic("SUBW", "Subtract (32-bit)", 3, 3),
		ic("AND", "Bitwise AND", 3, 3), ic("ANDI", "AND immediate", 3, 3),
		ic("OR", "Bitwise OR", 3, 3), ic("ORI", "OR immediate", 3, 3),
		ic("XOR", "Bitwise XOR", 3, 3), ic("XORI", "XOR immediate", 3, 3),
		ic("SLL", "Shift left logical", 3, 3), ic("SLLI", "Shift left logical immediate", 3, 3),
		ic("SRL", "Shift right logical", 3, 3), ic("SRLI", "Shift right logical immediate", 3, 3),
		ic("SRA", "Shift right arithmetic", 3, 3), ic("SRAI", "Shift right arithmetic immediate", 3, 3),
		ic("SLT", "Set if less than", 3, 3), ic("SLTI", "Set if less than immediate", 3, 3),
		ic("SLTU", "Set if less than unsigned", 3, 3), ic("SLTIU", "Set if less than unsigned immediate", 3, 3),
		ic("MUL", "Multiply", 3, 3), ic("MULH", "Multiply high", 3, 3),
		ic("MULHU", "Multiply high unsigned", 3, 3), ic("MULHSU", "Multiply high signed/unsigned", 3, 3),
		ic("DIV", "Divide", 3, 3), ic("DIVU", "Divide unsigned", 3, 3),
		ic("REM", "Remainder", 3, 3), ic("REMU", "Remainder unsigned", 3, 3),
		ic("MULW", "Multiply (32-bit)", 3, 3), ic("DIVW", "Divide (32-bit)", 3, 3),
		ic("LB", "Load byte", 2, 2), ic("LBU", "Load byte unsigned", 2, 2),
		ic("LH", "Load halfword", 2, 2), ic("LHU", "Load halfword unsigned", 2, 2),
		ic("LW", "Load word", 2, 2), ic("LWU", "Load word unsigned", 2, 2),
		ic("LD", "Load doubleword", 2, 2),
		ic("SB", "Store byte", 2, 2), ic("SH", "Store halfword", 2, 2),
		ic("SW", "Store word", 2, 2), ic("SD", "Store doubleword", 2, 2),
		ic("LUI", "Load upper immediate", 2, 2), ic("AUIPC", "Add upper immediate to PC", 2, 2),
		ic("BEQ", "Branch if equal", 3, 3), ic("BNE", "Branch if not equal", 3, 3),
		ic("BLT", "Branch if less than", 3, 3), ic("BGE", "Branch if greater or equal", 3, 3),
		ic("BLTU", "Branch if less than unsigned", 3, 3), ic("BGEU", "Branch if greater or equal unsigned", 3, 3),
		ic("JAL", "Jump and link", 1, 2), ic("JALR", "Jump and link register", 1, 3),
		i("JMP", "Unconditional jump"), i("CALL", "Call subroutine"),
		ic("RET", "Return", 0, 1), i("ECALL", "Environment call"), i("EBREAK", "Breakpoint"),
		i("FENCE", "Memory barrier"), i("CSR", "Control/status register access"),
		// Floating point.
		ic("FADDS", "FP add (single)", 3, 3), ic("FADDD", "FP add (double)", 3, 3),
		ic("FSUBS", "FP subtract (single)", 3, 3), ic("FSUBD", "FP subtract (double)", 3, 3),
		ic("FMULS", "FP multiply (single)", 3, 3), ic("FMULD", "FP multiply (double)", 3, 3),
		ic("FDIVS", "FP divide (single)", 3, 3), ic("FDIVD", "FP divide (double)", 3, 3),
		ic("FLW", "FP load word", 2, 2), ic("FLD", "FP load doubleword", 2, 2),
		ic("FSW", "FP store word", 2, 2), ic("FSD", "FP store doubleword", 2, 2),
		// Atomics.
		i("LRW", "Load-reserved word"), i("LRD", "Load-reserved doubleword"),
		i("SCW", "Store-conditional word"), i("SCD", "Store-conditional doubleword"),
		i("AMOSWAPW", "Atomic swap word"), i("AMOSWAPD", "Atomic swap doubleword"),
		i("AMOADDW", "Atomic add word"), i("AMOADDD", "Atomic add doubleword"),
	}
}

// riscvCrossPermute is the Zbkx crossbar permutation pair the assembler
// encodes as a documented superset of the Go toolchain: binutils 2.45
// assembles the same words (its xperm4 and xperm8 spellings are these very
// names upper-cased), the parity test's golden bytes are its, and go tool
// asm refuses both names.  The decoder refuses the words too, so the
// disassembler's supplementary naming table carries them.
func riscvCrossPermute() []string {
	return []string{
		"XPERM4", "XPERM8",
	}
}

// riscvZfa is the Zfa remainder the assembler encodes as a documented
// superset of the Go toolchain (the FLEQ and FLTQ compares the toolchain
// already carries stay out): the immediate loads, the min/max-with-sign
// forms, the rounds and the word-modulus conversion.  binutils 2.45
// assembles the same words (its fli.s, fminm.s, fround.s and fcvtmod.w.d
// spellings), the parity test's golden bytes are its, and go tool asm
// refuses every name here.  The immediate loads take the constant table's
// five-bit index where binutils spells a floating-point literal, and the
// two half-word moves binutils 2.45 itself refuses (fmvh.x.d, fmvp.d.x)
// stay out with it.
func riscvZfa() []string {
	return []string{
		"FLIS", "FLID", "FLIH",
		"FMINMS", "FMAXMS", "FMINMD", "FMAXMD",
		"FROUNDS", "FROUNDNXS", "FROUNDD", "FROUNDNXD",
		"FCVTMODWD",
	}
}

// riscvRounding is the FP conversion family's static rounding-mode
// spellings, the one dotted grammar the encoder accepts over a table base
// but the audit's mechanical derivation cannot see.  The encoder lays the
// suffix into funct3 exactly as binutils 2.45 does (every spelling below
// measured byte-identical against its fround.s/fcvt.w.s forms), and
// go tool asm (go1.27.3, measured 2026-10-28) splits the same suffix for
// the eight single/double float-to-int bases, so those forty names sit in
// the shared set beside its bare entries; every other name here, one
// hundred and forty-six of them, it refuses.  The modulus word joins with
// the rtz spelling alone: both oracles accept fcvtmod.w.d with rtz and
// reject every other mode, the encoder with it.  Names deliberately out:
// the bases whose rounding suffix binutils 2.45 itself refuses because the
// conversion is exact in that direction (fcvt.d.w, fcvt.d.wu, fcvt.q.w,
// fcvt.q.wu and the widenings fcvt.d.s, fcvt.s.h, fcvt.d.h, fcvt.q.s,
// fcvt.q.d, fcvt.q.h), and the three spellings no encoder row carries
// (fround.h, froundnx.h, fcvt.h.q, confirmed by binutils but awaiting the
// encoder).  The spellings are the disassembler's own render, so a
// disassembled conversion kernel re-assembles as it stands.
func riscvRounding() []string {
	bases := []string{
		// Float to int: the S/D forms the toolchain's parser splits the
		// suffix for, the H/Q forms it does not know at all.
		"FCVTWS", "FCVTWUS", "FCVTLS", "FCVTLUS",
		"FCVTWD", "FCVTWUD", "FCVTLD", "FCVTLUD",
		"FCVTWH", "FCVTWUH", "FCVTLH", "FCVTLUH",
		"FCVTWQ", "FCVTWUQ", "FCVTLQ", "FCVTLUQ",
		// Int to float: only the forms the destination cannot hold
		// exactly carry a rounding mode the oracles accept.
		"FCVTSW", "FCVTSWU", "FCVTSL", "FCVTSLU",
		"FCVTHW", "FCVTHWU", "FCVTHL", "FCVTHLU",
		"FCVTDL", "FCVTDLU",
		"FCVTQL", "FCVTQLU",
		// Float to float: only the narrowing directions round.
		"FCVTSD", "FCVTHD", "FCVTHS", "FCVTSQ", "FCVTDQ",
		// The Zfa rounds; the half-precision pair awaits its encoder row.
		"FROUNDS", "FROUNDNXS", "FROUNDD", "FROUNDNXD",
	}
	modes := []string{"RNE", "RTZ", "RDN", "RUP", "RMM"}
	names := make([]string, 0, len(bases)*5+1)
	for _, base := range bases {
		for _, mode := range modes {
			names = append(names, base+"."+mode)
		}
	}
	return append(names, "FCVTMODWD.RTZ")
}

// riscvZacas is the Zacas compare-exchange pair the assembler encodes as a
// documented superset of the Go toolchain: binutils 2.45 assembles the bare
// spellings relaxed (its amocas.w word is 0x28b6252f, no ordering bits,
// measured; unlike the bare RV64A spellings, whose class default the
// toolchain fixes to aqrl, the bare Zacas word names no ordering the
// suffixes would override), accepts all three ordering suffixes on both
// widths, and go tool asm refuses every spelling here.  The byte and
// halfword pair belongs to the Zabha lattice and joins with it.
func riscvZacas() []string {
	bases := []string{"AMOCASW", "AMOCASD"}
	names := make([]string, 0, len(bases)*4)
	names = append(names, bases...)
	for _, base := range bases {
		for _, sfx := range []string{"AQ", "RL", "AQRL"} {
			names = append(names, base+"."+sfx)
		}
	}
	return names
}

// riscvZabha is the byte and halfword atomic lattice the assembler encodes
// as a documented superset of the Go toolchain: binutils 2.45 assembles the
// nine arithmetic operations and the Zacas pair at the access widths funct3
// 0 (B) and 1 (H), bare and with all three ordering suffixes, the bare
// spellings relaxed exactly as binutils lays them (its amoswap.b word is
// 0x08b6052f, measured), while go tool asm refuses every spelling here.
// The load-reserved and store-conditional pair joins with no row: binutils
// itself refuses lr.b, lr.h, sc.b and sc.h, the reservation-set width is
// untouched by the extension, and the encoder with it.  The byte and
// halfword compare-exchange row is the zabha_zacas combination.
func riscvZabha() []string {
	bases := []string{
		"AMOSWAPB", "AMOADDB", "AMOANDB", "AMOORB", "AMOXORB",
		"AMOMINB", "AMOMAXB", "AMOMINUB", "AMOMAXUB", "AMOCASB",
		"AMOSWAPH", "AMOADDH", "AMOANDH", "AMOORH", "AMOXORH",
		"AMOMINH", "AMOMAXH", "AMOMINUH", "AMOMAXUH", "AMOCASH",
	}
	names := make([]string, 0, len(bases)*4)
	names = append(names, bases...)
	for _, base := range bases {
		for _, sfx := range []string{"AQ", "RL", "AQRL"} {
			names = append(names, base+"."+sfx)
		}
	}
	return names
}

// riscvZcb is the Zcb compressed byte and halfword access quintet the
// assembler encodes as a documented superset of the Go toolchain: binutils
// 2.45 assembles the same halfwords (its c.lbu, c.lhu, c.lh, c.sb and c.sh
// spellings, the prime-register grid measured word for word in the parity
// test), the offset spans its own (byte accesses 0-3, halfword accesses
// 0 and 2), and go tool asm refuses every name here.  The Zcb move and
// sign-injection septet (c.zext.b and friends) is a separate lattice and
// joins beside this one as riscvZcbArith.
func riscvZcb() []string {
	return []string{"CLBU", "CLHU", "CLH", "CSB", "CSH"}
}

// riscvZcbArith is the Zcb compressed move and sign-injection septet the
// assembler encodes as a documented superset of the Go toolchain: binutils
// 2.45 assembles the same halfwords (its c.zext.b, c.sext.b, c.zext.h,
// c.sext.h, c.zext.w, c.not and c.mul spellings, the prime-register grid
// measured word for word in the parity test), and go tool asm refuses
// every name here.  The ratified encodings work in place on one prime
// register, so the unary six carry that register alone and c.mul the
// source and destination pair; the draft-era separate-rs1' two-register
// spelling is refused by binutils 2.45 in every operand shape it is
// offered.  The feature lattice, measured on binutils 2.45 (2026-10-29):
// c.sext.b, c.zext.h and c.sext.h assemble under Zcb plus Zbb only; the
// specification's Zbb requirement binds c.zext.b and c.not too, but
// binutils 2.45 itself assembles both under Zcb alone, so the measured
// gate is recorded here rather than the spec's; c.mul needs Zcb plus a
// multiply (M or Zmmul, refused under rv64ic_zcb without either);
// c.zext.w needs Zcb plus Zba on RV64 alone (refused under rv64i_zcb,
// under rv64i_zba and under rv32i_zcb_zba, measured with its words 0x9c71
// for s0, 0x9d71 for a0 and 0x9ff1 for a5).  The original six assemble
// identically on rv32 and rv64, the width-bound seventh with them on
// rv64; the assembler models no -march, so the lattice lives in this note
// and in the encoder's own acceptance.
func riscvZcbArith() []string {
	return []string{"CZEXTB", "CSEXTB", "CZEXTH", "CSEXTH", "CZEXTW", "CNOT", "CMUL"}
}

// riscvZfbfmin is the Zfbfmin bfloat16 conversion pair the assembler
// encodes as a documented superset of the Go toolchain: binutils 2.45
// assembles fcvt.bf16.s bare with the dynamic rounding mode (its
// 0x4480f053, rm riding funct3 alone) and with all five static modes, and
// fcvt.s.bf16 bare only, the widening exact in that direction (measured:
// a rounding mode on fcvt.s.bf16 is "illegal operands").  The half and
// double bfloat16 crossings binutils itself refuses stay out with it, and
// go tool asm refuses every spelling here.
func riscvZfbfmin() []string {
	names := []string{"FCVTBF16S"}
	for _, mode := range []string{"RNE", "RTZ", "RDN", "RUP", "RMM"} {
		names = append(names, "FCVTBF16S."+mode)
	}
	return append(names, "FCVTSBF16")
}

// riscvZimop is the Zimop may-be-operation battery the assembler encodes as
// a documented superset of the Go toolchain: binutils 2.45 assembles all
// thirty-two mop.r selectors (rd and rs1 riding the word the selector bits
// leave open, its 0x81c5c573 for mop.r.0 a0, a1, measured) and the eight
// mop.rr selectors (rd, rs1 and rs2), while go tool asm refuses every name
// here.  The spellings name the selector: MOP.R.<num>, MOP.RR.<num>.
func riscvZimop() []string {
	names := make([]string, 0, 40)
	for n := range 32 {
		names = append(names, fmt.Sprintf("MOP.R.%d", n))
	}
	for n := range 8 {
		names = append(names, fmt.Sprintf("MOP.RR.%d", n))
	}
	return names
}

// riscvZcmop is the Zcmop compressed may-be-operation set: the eight odd
// selectors binutils 2.45 assembles as fixed halfwords (its c.mop.1 word is
// 0x6081, measured; the even code points are the C.MOP.R pair the
// extension reserves for implementations that need a destination, and
// binutils carries no spelling for them).  go tool asm refuses every name
// here.
func riscvZcmop() []string {
	names := make([]string, 0, 8)
	for _, n := range []int{1, 3, 5, 7, 9, 11, 13, 15} {
		names = append(names, fmt.Sprintf("CMOP%d", n))
	}
	return names
}

// riscvZicfilp is the Zicfilp landing pad: LPAD, the one instruction
// binutils 2.45 expands as AUIPC x0 with the 20-bit pad value in its
// immediate field (measured: lpad 100 is 0x00064017, the range of the
// value its own "lui expression" check bounds).  The go toolchain knows
// neither the instruction nor the name.
func riscvZicfilp() []string {
	return []string{"LPAD"}
}

// riscvAtomicOrder is the AMO family's acquire/release ordering suffixes the
// assembler encodes as a documented superset of the Go toolchain: the
// toolchain fixes the ordering bits per class (aqrl on every AMO, aq on LR,
// rl on SC) and refuses every other spelling, while binutils 2.45 assembles
// all three suffixes on all twenty-two names of the family (its
// amoswap.w.aq, lr.w.rl and sc.d.aqrl spellings), so the suffix names land
// beside the bare spellings the toolchain's own words keep.  The parity
// test's golden bytes are binutils's own, and the render restores the suffix
// a word carries, so a disassembled atomic kernel re-assembles to the
// identical bytes.
func riscvAtomicOrder() []string {
	bases := []string{
		"LRW", "LRD", "SCW", "SCD",
		"AMOSWAPW", "AMOSWAPD", "AMOADDW", "AMOADDD",
		"AMOXORW", "AMOXORD", "AMOANDW", "AMOANDD",
		"AMOORW", "AMOORD", "AMOMINW", "AMOMIND",
		"AMOMAXW", "AMOMAXD", "AMOMINUW", "AMOMINUD",
		"AMOMAXUW", "AMOMAXUD",
	}
	names := make([]string, 0, len(bases)*3)
	for _, base := range bases {
		for _, sfx := range []string{"AQ", "RL", "AQRL"} {
			names = append(names, base+"."+sfx)
		}
	}
	return names
}
