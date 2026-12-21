// Copyright (c) 2026 Petr Balvín <opensource@petrbalvin.org> (https://petrbalvin.org)
// SPDX-License-Identifier: BSD-3-Clause

package arch

import "fmt"

func buildLOONG64() *Table {
	return newTable(LOONG64, loong64Registers(), relaxCounts(mergedInstrs(loong64Summaries(), commonGeneratedInstrs, loong64GeneratedInstrs, loong64Aliases(), loong64LeadingCounts(), loong64VectorSaturations())))
}

// loong64LeadingCounts is the LSX and LASX vclz, vclo, xvclz and xvclo family
// the assembler encodes as a documented superset of the Go toolchain:
// binutils loongarch64-linux-gnu-as 2.46.1 assembles the same words under its
// vclz.b-style spellings, the parity test's golden bytes are its, and
// go tool asm refuses every name here with its uniform "unrecognized
// instruction" sentence (measured go1.27.3, 2026-10-31; the words are pinned
// both ways in asm/loong64_clzclo_sat_test.go).  The spellings are the
// census's own house names, source first and destination last.
func loong64LeadingCounts() []string {
	return []string{
		"VCLOB", "VCLOH", "VCLOW", "VCLOD",
		"VCLZB", "VCLZH", "VCLZW", "VCLZD",
		"XVCLOB", "XVCLOH", "XVCLOW", "XVCLOD",
		"XVCLZB", "XVCLZH", "XVCLZW", "XVCLZD",
	}
}

// loong64VectorSaturations is the LSX and LASX vsat and xvsat saturation
// family the assembler encodes as a documented superset of the Go toolchain,
// the same standing as loong64LeadingCounts above: binutils 2.46.1 lays the
// words (its vsat.wu $vr0, $vr1, 5 spelling is the census golden 20942873),
// the immediate window is the element width's bit count minus one, and
// go tool asm refuses all twelve names.
func loong64VectorSaturations() []string {
	return []string{
		"VSATB", "VSATH", "VSATW", "VSATBU", "VSATHU", "VSATWU",
		"XVSATB", "XVSATH", "XVSATW", "XVSATBU", "XVSATHU", "XVSATWU",
	}
}

// loong64Aliases are branch spellings the assembler front-end accepts in
// addition to the generated opcode table (notably JAL, BFPF and BFPT).
func loong64Aliases() []string {
	return []string{"JAL", "BFPF", "BFPT"}
}

func loong64Summaries() map[string]Instr { return toMap(loong64Curated()) }

// loong64Registers builds the LoongArch (loong64) register file: 32 integer
// (R), 32 floating-point (F), the FP control/status (FCSR) and condition-code
// (FCC) banks, the LSX/LASX SIMD vector registers (V and X), in the toolchain's
// own bank order, and the integer ABI aliases the SDK's own assembler resolves.
//
// The special banks are registered in full, FCSR0-FCSR31 and FCC0-FCC31,
// because the names exist in full: the toolchain's register map is built from
// REG_FCSR0..REG_FCSR31 and REG_FCC0..REG_FCC31 alike
// (cmd/asm/internal/arch/arch.go), its listing renders every name in the
// banks (cmd/internal/obj/loong64/list.go), and this SDK's resolver mirrors
// that range on purpose (loong64RegNum, asm/loong64_encode.go).  Where the
// banks stop being encodable is the assembler's operand-class boundary, not
// the registry's: rclass (cmd/internal/obj/loong64/asm.go) classes FCSR past
// 3 and FCC past 7 GOK, so MOVV R4, FCSR31 refuses to encode everywhere,
// while FCSR0-FCSR3 and FCC0-FCC7 ride the CSR moves, and the runtime's own
// preempt_loong64.s names FCC0-FCC7 and FCSR0 in kernel code.  A name past
// the bank (FCSR32, FCC32) the toolchain does not know at all, and the
// registry knows it neither.
func loong64Registers() []Register {
	var regs []Register
	add := func(name string, class RegClass, desc string) {
		regs = append(regs, Register{Name: name, Class: class, Desc: desc})
	}
	for i := 0; i <= 31; i++ {
		add(fmt.Sprintf("R%d", i), GPR, "integer register")
	}
	for i := 0; i <= 31; i++ {
		add(fmt.Sprintf("F%d", i), Float, "floating-point register")
	}
	for i := 0; i <= 31; i++ {
		add(fmt.Sprintf("FCSR%d", i), Special, "FP control and status register")
	}
	for i := 0; i <= 31; i++ {
		add(fmt.Sprintf("FCC%d", i), Special, "FP condition code flag")
	}
	for i := 0; i <= 31; i++ {
		add(fmt.Sprintf("V%d", i), VecSIMD, "LSX 128-bit vector register")
	}
	for i := 0; i <= 31; i++ {
		add(fmt.Sprintf("X%d", i), VecSIMD, "LASX 256-bit vector register")
	}
	// Integer ABI aliases.  These are not toolchain names: measured go1.27.3,
	// GOARCH=loong64 go tool asm answers every bare alias "illegal or missing
	// addressing mode for symbol <NAME>", the archLoong64 register map
	// (cmd/asm/internal/arch/arch.go) carries only the numbered banks, the
	// SB/FP/PC pseudos and the lower-case g, which replaces R22 (the map
	// deletes R22 on purpose).  The aliases are this SDK's own superset, the
	// same standing as the MOV, B and BL mnemonic spellings: loong64RegNum
	// (asm/loong64_encode.go) resolves every name below to exactly its
	// canonical register number, and the encodings are byte-identical to the
	// canonical statements (measured with gasm asm over MOVV R4, <alias>
	// against MOVV R4, Rn; gasm dis renders the canonical Rn back).  The
	// registry describes what gasm assembles, so hover, completion and vet
	// answer each alias the way the assembler takes it: its register.
	for _, n := range []string{"ZERO", "RA", "LINK", "TP", "G", "CTXT", "TMP"} {
		add(n, GPR, "integer ABI alias")
	}
	for i := 0; i <= 7; i++ {
		add(fmt.Sprintf("A%d", i), GPR, "argument/result register")
	}
	for i := 0; i <= 8; i++ {
		add(fmt.Sprintf("T%d", i), GPR, "temporary")
	}
	for i := 0; i <= 8; i++ {
		add(fmt.Sprintf("S%d", i), GPR, "saved register")
	}
	// FP and SP stay out of the table on purpose.  The resolver reads a bare
	// FP as R22 and a bare SP as R3, the LoongArch ABI frame and stack
	// pointers, but both words are Plan 9 pseudo-registers on every
	// architecture (arch.IsPseudoReg) and their dominant loong64 spelling is
	// the frame reference, x+0(FP) and x-8(SP), the virtual frame.  The editor
	// resolves words, not positions: registering either alias would let the
	// table shadow the pseudo-register hover documentation (handlers.go
	// consults the table before arch.PseudoRegDesc) and duplicate the pseudo
	// completion constant.  The lsp TestLoong64AbiAliasesAnswerRegistry pins
	// both sides of that boundary.
	return regs
}

// loong64Curated is a hand-written subset of common LoongArch instructions
// carrying summaries.  The authoritative, complete set is loong64GeneratedInstrs.
// Every entry must exist in a real assembler: a name gasm encodes (the
// documented superset spellings below) or one the toolchain's own table
// recognises.  A name no assembler knows is a phantom that misleads
// completion and hover and inflates the audit's backlog;
// TestLOONG64CuratedNamesKnownSomewhere refuses it.
func loong64Curated() []Instr {
	return []Instr{
		ic("ADD", "Integer add (word)", 3, 3), ic("ADDW", "Add word", 3, 3),
		// The trailing D is the FP double width, not an integer doubleword:
		// ADDD is fadd.d and its siblings below are fsub.d, fmul.d and
		// fdiv.d (the toolchain's instOp table); the integer .d forms are
		// the ADDV family.  The F forms are the single-precision siblings,
		// fadd.s and kin.
		ic("ADDD", "FP add (double)", 3, 3), ic("ADDF", "FP add (single)", 3, 3),
		ic("SUB", "Subtract (word)", 3, 3), ic("SUBW", "Subtract word", 3, 3),
		ic("SUBD", "FP subtract (double)", 3, 3), ic("SUBF", "FP subtract (single)", 3, 3),
		ic("AND", "Bitwise AND", 3, 3),
		ic("OR", "Bitwise OR", 3, 3),
		ic("XOR", "Bitwise XOR", 3, 3),
		ic("NOR", "Bitwise NOR", 3, 3),
		ic("MUL", "Multiply (word)", 3, 3), ic("MULW", "Multiply word", 3, 3),
		ic("MULD", "FP multiply (double)", 3, 3), ic("MULF", "FP multiply (single)", 3, 3),
		ic("DIV", "Divide (word)", 3, 3), ic("DIVW", "Divide word", 3, 3),
		ic("DIVD", "FP divide (double)", 3, 3), ic("DIVF", "FP divide (single)", 3, 3),
		ic("SLL", "Shift left logical", 3, 3), ic("SRL", "Shift right logical", 3, 3),
		ic("SRA", "Shift right arithmetic", 3, 3), ic("ROTR", "Rotate right", 3, 3),
		ic("BEQ", "Branch if equal", 3, 3), ic("BNE", "Branch if not equal", 3, 3),
		ic("BLT", "Branch if less than", 3, 3), ic("BGE", "Branch if greater or equal", 3, 3),
		ic("BLTU", "Branch if less than unsigned", 3, 3), ic("BGEU", "Branch if greater or equal unsigned", 3, 3),
		// B and BL are gasm's raw spellings of the b/bl branches, a documented
		// superset: the toolchain knows the opcodes only through its JMP and
		// CALL pseudos and answers the bare names "unrecognized instruction".
		ic("B", "Unconditional branch", 1, 1), ic("BL", "Branch with link", 1, 1),
		ic("JIRL", "Jump indirect with link", 1, 3),
		ic("RET", "Return", 0, 1), ic("NOP", "No operation", 0, 1),
		i("SYSCALL", "System call"), i("BREAK", "Breakpoint"), i("DBAR", "Barrier"),
		// The unsuffixed MOV is a documented gasm superset, the MOVV alias:
		// the toolchain answers the bare name "unrecognized instruction".
		ic("MOV", "Move register", 2, 2),
	}
}
