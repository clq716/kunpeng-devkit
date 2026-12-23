// Copyright (c) 2026 Petr Balvín <opensource@petrbalvin.org> (https://petrbalvin.org)
// SPDX-License-Identifier: BSD-3-Clause

package arch

import "fmt"

func buildARM64() *Table {
	return newTable(ARM64, arm64Registers(), relaxCounts(mergedInstrs(arm64Summaries(), commonGeneratedInstrs, arm64GeneratedInstrs, arm64Aliases())))
}

// arm64Aliases are the branch/jump spellings the assembler front-end accepts in
// addition to the generated opcode table (notably the unconditional B and BL).
func arm64Aliases() []string {
	return []string{
		"B", "BL", "BCS", "BHS", "BCC", "BLO", "BMI", "BPL", "BVS", "BVC",
		"BHI", "BLS", "CBZW", "CBNZW", "ADR", "ADRP",
	}
}

// arm64Summaries returns the curated documentation/operand-count table keyed by
// upper-case mnemonic; it enriches the complete generated name list.
func arm64Summaries() map[string]Instr { return toMap(arm64Curated()) }

// arm64Registers builds the arm64 (AArch64) register file: 31 integer (R)
// registers with their special aliases, the scalar floating-point (F) and
// 128-bit SIMD (V) banks, and the SVE scalable-vector, predicate and
// predicate-as-counter banks (Z, P and PN), in the toolchain's own bank
// order.
func arm64Registers() []Register {
	var regs []Register
	add := func(name string, class RegClass, desc string) {
		regs = append(regs, Register{Name: name, Class: class, Desc: desc})
	}

	// General-purpose integer registers R0-R30.
	for i := 0; i <= 30; i++ {
		add(fmt.Sprintf("R%d", i), GPR, "64-bit general-purpose register")
	}
	add("R18_PLATFORM", GPR, "R18 under its toolchain-reserved Windows name (an alias of R18)")
	add("ZR", Special, "zero register (reads as 0)")
	// The frame pseudo owns the word SP on arm64.  The toolchain's arm64
	// register map (cmd/asm/internal/arch, archArm64) binds "SP" to its
	// pseudo REGSP and spells the hardware stack pointer RSP, never SP:
	// GOARCH=arm64 go tool asm takes a bare MOVD RSP, R0 and every frame
	// reference local-8(SP), and refuses a bare SP as an operand
	// ("illegal use of pseudo-register in MOVD", measured go1.27.3).
	// Registering SP let the table shadow the pseudo-register hover
	// documentation (lsp/handlers.go consults the table before
	// arch.PseudoRegDesc) and duplicate the pseudo completion constant on
	// the frame grammar x-8(SP), the dominant spelling of the word here.
	// The loong64 bank leaves both words to the pseudo for the same
	// reason, riscv.go records the FP side of the boundary, and the lsp
	// TestARM64SpAnsweringTheFramePseudo pins this one.  gasm's resolver
	// still numbers a bare SP at the encoding it shares with R31 as a
	// documented superset (asm/arm64_encode.go), beside the bare-FP-at-
	// R29 numbering this bank already carries.  LR keeps its entry on the
	// opposite verdict: the toolchain's arm64 map answers a bare
	// MOVD LR, R0 as the hardware R30 alias (measured go1.27.3), so no
	// pseudo collides with the word here.
	add("LR", Special, "link register (alias of R30)")
	// The program counter pseudo owns the word PC, exactly as the frame
	// pseudo above owns SP: the toolchain's arm64 map binds "PC" to its
	// pseudo RPC, refuses a bare PC as a register operand ("illegal use of
	// pseudo-register in MOVD", measured go1.27.3) and reads the n(PC)
	// branch spelling through the pseudo; gasm's resolver numbers no bare
	// PC either (arm64RegNum, asm/arm64_encode.go, answers "invalid
	// register operand in MOVD", and the assembler takes JMP PC as an
	// undefined label), so no statement either tool assembles resolves
	// this word through the table.  Every consumer reaches PC by the
	// parsed pseudo string instead: the asm/link.go verdicts name it in
	// their own switches ahead of toolchainRegister, vet's registerName
	// and branchTargetRef check arch.IsPseudoReg, and the branch encoder
	// reads Base "PC" from the parser.  A table entry therefore only
	// shadowed the pseudo hover and duplicated the completion constant,
	// the boundary the lsp TestARM64PcAnsweringTheBranchPseudo pins with
	// the arch negative pin beside it.  SB draws the opposite line and is
	// recorded for the same editor questions: it is a real arm64 hint the
	// toolchain encodes (a bare SB assembles to ff 30 03 d5, measured
	// go1.27.3), so the mnemonic tables carry that word beside the pseudo
	// constant completion while this registry carries neither.
	add("RSP", Special, "hardware stack pointer (register 31)")

	// Floating-point / SIMD registers: F (scalar FP) and V (vector).
	for i := 0; i <= 31; i++ {
		add(fmt.Sprintf("F%d", i), Float, "floating-point register")
		add(fmt.Sprintf("V%d", i), VecARM, "128-bit SIMD/vector register")
	}

	// SVE banks: the scalable vector registers Z0-Z31, the predicate
	// registers P0-P15 and the predicate-as-counter views PN0-PN15, in the
	// toolchain's own bank order.  These are the toolchain's names, not an
	// invented superset: measured go1.27.3, the arm64 register map
	// (cmd/asm/internal/arch, archArm64) parses Z0, Z31, P0, P15, PN0 and
	// PN15 as register operands, each surfacing only the pairing refusal
	// "illegal combination ... REG NONE NONE GOK" because bare MOVD takes
	// no SVE operand, while one name past each bank (Z32, P16, PN16)
	// reaches the parser's symbol fallback and dies with "illegal or
	// missing addressing mode for symbol", the toolchain's own words for a
	// name its map does not carry.  gasm reaches the same names through the
	// extension layer: ExtZReg, ExtPReg and ExtPNReg (arch/arm64_ext.go)
	// parse and encode them, and the assembler's text-to-bytes battery
	// lays golden words for spellings across the banks, from the arranged
	// steps of ZINCP P14.S, Z26.S to the vector-length counter reads of
	// PCNTP VLx2, PN0.B, R0 and PCNTP VLx2, PN6.D, R5.  Where a bank stops
	// being encodable is the assembler's operand-class boundary, not the
	// registry's, exactly the loong64 FCSR and FCC precedent: the forms
	// that spell a counter they write (PPTRUE, the PWHILE lattice, the
	// multi-vector load and store governors) take PN8-PN15 alone and
	// refuse the low half with "outside PN8-PN15", while the read-only
	// PCNTP vector-length forms walk the whole PN0-PN15 bank and refuse
	// only PN16 with "outside PN0-PN15" (asm/arm64_ext_asm_test.go).  The
	// editor resolves
	// words, and every name in the three banks exists.  None of them is a
	// mnemonic: the instruction listing, and with it the `gasm dis` and
	// `go tool asm` renderings it feeds, is untouched by a register entry
	// (the same boundary the loong64 bank pins at tab.Lookup).
	for i := 0; i <= 31; i++ {
		add(fmt.Sprintf("Z%d", i), VecARM, "SVE scalable vector register")
	}
	for i := 0; i <= 15; i++ {
		add(fmt.Sprintf("P%d", i), Mask, "SVE predicate register")
	}
	for i := 0; i <= 15; i++ {
		add(fmt.Sprintf("PN%d", i), Mask, "SVE predicate-as-counter register")
	}
	return regs
}

// arm64Curated returns the hand-written subset of arm64 (AArch64) instructions
// that carry a summary and/or an operand-count range.  32-bit operations carry
// a W suffix.  The authoritative, complete set is arm64GeneratedInstrs.
func arm64Curated() []Instr {
	var t []Instr

	// Data movement (loads and stores are MOVx with a memory operand).
	for _, m := range []string{
		"MOVB", "MOVBU", "MOVH", "MOVHU", "MOVW", "MOVWU", "MOVD",
		"FMOVS", "FMOVD",
	} {
		t = append(t, ic(m, "Move / load / store", 2, 2))
	}
	for _, m := range []string{"MOVK", "MOVN", "MOVZ", "MOVKW", "MOVNW", "MOVZW"} {
		t = append(t, i(m, "Move wide constant"))
	}
	for _, m := range []string{"ADR", "ADRP"} {
		t = append(t, ic(m, "Address of label/page", 2, 2))
	}

	// Integer arithmetic and logic (64-bit and W 32-bit forms).
	for _, op := range []string{"ADD", "ADDS", "SUB", "SUBS", "AND", "ANDS", "ORR", "ORN", "EOR", "EON", "BIC", "BICS", "ADC", "ADCS", "SBC", "SBCS"} {
		t = append(t, i(op, op+" (64-bit)"))
		t = append(t, i(op+"W", op+" (32-bit)"))
	}
	for _, op := range []string{"NEG", "NGC", "MVN"} {
		t = append(t, i(op, op+" (64-bit)"))
		t = append(t, i(op+"W", op+" (32-bit)"))
	}
	for _, op := range []string{"MUL", "MNEG", "SMULL", "UMULL", "SMULH", "UMULH", "MADD", "MSUB", "SMADDL", "UMADDL", "SMSUBL", "UMSUBL"} {
		t = append(t, i(op, "Multiply / multiply-accumulate"))
	}
	for _, op := range []string{"UDIV", "SDIV", "UDIVW", "SDIVW"} {
		t = append(t, ic(op, "Divide", 3, 3))
	}

	// Shifts, rotates and bit manipulation.
	for _, op := range []string{"LSL", "LSR", "ASR", "ROR"} {
		t = append(t, i(op, op+" shift"))
		t = append(t, i(op+"W", op+" shift (32-bit)"))
	}
	for _, op := range []string{"LSLV", "LSRV", "ASRV", "RORV", "LSLVW", "LSRVW", "ASRVW", "RORVW"} {
		t = append(t, i(op, "Variable shift"))
	}
	for _, op := range []string{"RBIT", "REV", "REV16", "REV32", "REV64", "CLZ", "CLS", "RBITW", "REVW", "CLZW", "CLSW"} {
		t = append(t, ic(op, "Bit manipulation", 2, 2))
	}
	for _, op := range []string{"UBFX", "SBFX", "UBFM", "SBFM", "BFXIL", "EXTR"} {
		t = append(t, i(op, "Bitfield extract"))
	}

	// Compare and test.
	for _, op := range []string{"CMP", "CMN", "TST"} {
		t = append(t, i(op, op+" (64-bit)"))
		t = append(t, i(op+"W", op+" (32-bit)"))
	}

	// Conditional select.
	for _, op := range []string{"CSEL", "CSINC", "CSINV", "CSNEG", "CSET", "CSETM", "CINC", "CINV", "CNEG"} {
		t = append(t, i(op, "Conditional select"))
		t = append(t, i(op+"W", "Conditional select (32-bit)"))
	}
	for _, op := range []string{"CCMP", "CCMN", "CCMPW", "CCMNW"} {
		t = append(t, i(op, "Conditional compare"))
	}

	// Control flow.
	t = append(t, ic("B", "Unconditional branch", 1, 1))
	t = append(t, ic("BL", "Branch with link", 1, 1))
	// The condition list is the toolchain's verdict, not the architectural
	// whole: GOARCH=arm64 go tool asm takes the sixteen conditions below
	// and refuses BAL and BNV at the mnemonic level, `unrecognized
	// instruction "BAL"` (measured, go1.27.3; BNV beside it, and beside
	// every arrangement probed: bare, labelled, PC-relative and register
	// targets, the lower-case spellings, the W-suffixed BALW and BNVW, and
	// the dotted B.AL and B.NV, which answer `unrecognized suffix`).  The
	// architectural AL branch is spelled as the plain unconditional B
	// above, and NV encodes nothing, so neither name enters the table.
	for _, cc := range []string{
		"EQ", "NE", "CS", "HS", "CC", "LO", "MI", "PL", "VS", "VC",
		"HI", "LS", "GE", "LT", "GT", "LE",
	} {
		t = append(t, ic("B"+cc, "Conditional branch", 1, 1))
	}
	for _, op := range []string{"CBZ", "CBNZ", "TBZ", "TBNZ"} {
		t = append(t, i(op, "Compare/test and branch"))
		t = append(t, i(op+"W", "Compare/test and branch (32-bit)"))
	}
	t = append(t, ic("RET", "Return", 0, 1))
	t = append(t, ic("BR", "Branch to register", 1, 1))
	t = append(t, ic("BLR", "Branch with link to register", 1, 1))
	t = append(t, ic("NOP", "No operation", 0, 1))
	t = append(t, ic("BRK", "Breakpoint", 0, 1))
	for _, op := range []string{"SVC", "HVC", "SMC"} {
		t = append(t, i(op, "Exception generation"))
	}
	for _, op := range []string{"DMB", "DSB", "ISB"} {
		t = append(t, i(op, "Barrier"))
	}
	for _, op := range []string{"MRS", "MSR"} {
		t = append(t, ic(op, "System register access", 2, 2))
	}

	// Atomics (LSE and load-exclusive/store-exclusive).
	for _, op := range []string{
		"LDAXR", "LDAXRB", "LDAXRH", "LDAXRW", "STXR", "STXRB", "STXRH", "STXRW",
		"LDAR", "LDARB", "LDARH", "LDARW", "STLR", "STLRB", "STLRH", "STLRW",
		"LDADD", "LDCLR", "LDEOR", "LDSET", "SWP", "CAS", "CASAL", "CASL",
	} {
		t = append(t, i(op, "Atomic memory operation"))
	}

	// Register-pair loads and stores.
	for _, op := range []string{"LDP", "STP", "LDPW", "STPW", "FLDPD", "FSTPD"} {
		t = append(t, ic(op, "Register-pair load or store", 2, 2))
	}

	// Cache maintenance and prefetch.
	t = append(t, i("DC", "Data cache maintenance"))
	t = append(t, i("PRFM", "Memory prefetch"))
	for _, op := range []string{"LDADDAL", "LDCLRAL", "LDORAL", "SWPAL"} {
		t = append(t, i(op, "Atomic memory operation with acquire and release semantics"))
	}

	// Cryptographic extensions.
	for _, op := range []string{"AESE", "AESD", "AESMC", "AESIMC"} {
		t = append(t, i(op, "AES round"))
	}
	for _, op := range []string{
		"SHA1C", "SHA1P", "SHA1M", "SHA1H", "SHA1SU0", "SHA1SU1",
		"SHA256H", "SHA256H2", "SHA256SU0", "SHA256SU1",
		"SHA512H", "SHA512H2", "SHA512SU0", "SHA512SU1",
	} {
		t = append(t, i(op, "SHA round"))
	}
	for _, op := range []string{"VEOR3", "VBCAX", "VXAR", "VRAX1"} {
		t = append(t, i(op, "Three-way XOR / rotate crypto vector operation"))
	}

	// Floating-point scalar.
	for _, op := range []string{
		"FADD", "FSUB", "FMUL", "FDIV", "FNEG", "FABS", "FSQRT", "FMIN", "FMAX",
		"FMADD", "FMSUB", "FNMADD", "FNMSUB", "FCMP", "FCMPE",
		"FCVT", "FCVTZS", "FCVTZU", "FCVTNS", "FCVTNU", "FCVTAS", "FCVTAU",
		"SCVTF", "UCVTF", "FRINTM", "FRINTN", "FRINTP", "FRINTZ",
	} {
		t = append(t, i(op, "Floating-point operation"))
	}
	t = append(t, i("FMOV", "Floating-point move"))

	// NEON / SIMD vector (arrangement carried by the operand suffix).
	for _, op := range []string{
		"VADD", "VSUB", "VMUL", "VMLA", "VMLS", "VNEG", "VABS", "VMIN", "VMAX",
		"VAND", "VORR", "VEOR", "VBIC", "VBIF", "VBSL", "VNOT",
		"VDUP", "VMOV", "VMOVI", "VMOVQ",
		"VLD1", "VLD2", "VLD3", "VLD4", "VST1", "VST2", "VST3", "VST4",
		"VCNT", "VREV16", "VREV32", "VREV64", "VUZP1", "VUZP2", "VZIP1", "VZIP2", "VTRN1", "VTRN2",
		"VSHL", "VSHR", "VSSHLL", "VUSHR", "VEXT", "VTBL", "VTBX",
		"VADDV", "VUMAXV", "VUMINV", "VSMAXV", "VSMINV",
		"VFADD", "VFSUB", "VFMUL", "VFDIV", "VFNEG", "VFABS", "VFMIN", "VFMAX",
		"VFMLA", "VFMLS", "VFCVT", "VSCVTF", "VUCVTF", "VFCMEQ", "VFCMGT", "VFCMLT",
		"VCMPEQ", "VCMPGT", "VCMPGE", "VSHLL",
	} {
		t = append(t, i(op, "NEON SIMD vector operation"))
	}

	// The structure loads/stores' writeback spellings are table rows of
	// their own.  The live toolchain assembles the post-index .P form of
	// every plain structure member: VLD1.P beside VLD1 through VLD4R.P
	// beside VLD4R on the load side, VST1.P beside VST1 through VST4.P
	// beside VST4 on the store side (measured, GOARCH=arm64 go tool asm,
	// go1.27.3; the bytes hold gasm's, pinned statement for statement in
	// the asm package's writeback oracle-parity test), while the generated
	// name lists carry the plain forms alone.  The Lookup mirror answers a
	// .P spelling with the stripped base, so a statement still resolves,
	// but the table's own name list offered completion none of the twelve
	// and the audit carried them as beyond-table candidates.  The
	// store side has no replicate member beside the loads' VLD1R..VLD4R:
	// VST1R answers `unrecognized instruction`, so no VST1R.P..VST4R.P
	// spelling exists to list.
	for _, op := range []string{
		"VLD1.P", "VLD2.P", "VLD3.P", "VLD4.P",
		"VLD1R.P", "VLD2R.P", "VLD3R.P", "VLD4R.P",
		"VST1.P", "VST2.P", "VST3.P", "VST4.P",
	} {
		t = append(t, i(op, "NEON SIMD structure load/store with writeback"))
	}

	return t
}
