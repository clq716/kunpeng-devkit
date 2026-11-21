// Copyright (c) 2026 Petr Balvín <opensource@petrbalvin.org> (https://petrbalvin.org)
// SPDX-License-Identifier: BSD-3-Clause

// Package arch provides architecture-specific metadata for GAsm: the register
// files and instruction tables for the four architectures, generated from
// the Go toolchain's own assembler source, and the extension registry of
// hand-maintained instructions the toolchain does not know at all.  The
// metadata powers completion, hover documentation, semantic highlighting
// and the "unknown instruction" check; being pure data, it serves any layer.
package arch

import (
	"slices"
	"strings"
)

// Arch identifies a target instruction set.
type Arch string

// Supported architectures.
const (
	AMD64   Arch = "amd64"
	ARM64   Arch = "arm64"
	RISCV   Arch = "riscv"
	LOONG64 Arch = "loong64"
	Unknown Arch = ""
)

// FromFilename guesses the target architecture from a source file name.
// It reads a GOROOT corpus name the way its author intends rather than by
// go/build's goodOSArchFile rule verbatim: the architecture is named by
// any full underscore segment, the rightmost one winning, and by the whole
// stem of a bare name.  So foo_amd64.s, sys_darwin_arm64.s and
// foo_amd64_test.s name their architecture as go/build reads them, and the
// corpus spellings go/build buries also answer: an architecture segment
// behind junk trailers (asm_darwin_arm64_gc.s is an arm64 file), a flipped
// pair (sys_arm64_darwin.s), and a file whose name is the architecture
// alone (amd64.s, which go/build's no-prefix rule keeps generic).  The
// leading rules stay go/build's: directories are stripped, the name is cut
// at its first dot, everything before the first underscore is ignored
// (amd64_kernels.s names nothing), and the segment match is case-sensitive
// (foo_AMD64.s names nothing).  Any other name narrows nothing: not one
// whose segment merely contains an architecture name (x_loong64y.s), not a
// bare GOOS (linux.s), and not an unsupported port: a name carrying an
// architecture gasm does not assemble for (vlop_arm.s, arm.s) reports
// Unknown so the caller's own port filter decides.  It returns Unknown
// when the name narrows nothing.
func FromFilename(name string) Arch {
	if i := strings.LastIndexByte(name, '/'); i >= 0 {
		name = name[i+1:]
	}
	name, _, _ = strings.Cut(name, ".")
	i := strings.Index(name, "_")
	if i < 0 {
		// A bare name: the stem itself is the segment, the spelling a
		// corpus tree names a single-architecture file with.
		return segArch(name)
	}
	segs := strings.Split(name[i:], "_")
	// The rightmost architecture segment names the file, so the go/build
	// trailing position decides first and a corpus trailer (_gc, _test
	// and friends) buries the segment earlier without losing it.
	for _, seg := range slices.Backward(segs) {
		if a := segArch(seg); a != Unknown {
			return a
		}
	}
	return Unknown
}

// segArch names the architecture a single underscore segment spells,
// case-sensitively as go/build's segment match is.  A GOOS, an
// unsupported port and free text name nothing: an architecture gasm does
// not assemble for stays Unknown for the caller's port filter.
func segArch(seg string) Arch {
	switch seg {
	case "amd64":
		return AMD64
	case "arm64":
		return ARM64
	case "riscv64":
		return RISCV
	case "loong64":
		return LOONG64
	}
	return Unknown
}

// RegClass classifies a register for highlighting and completion grouping.
type RegClass int

// Register classes.
const (
	GPR     RegClass = iota // general-purpose integer register
	GPRSub                  // sized sub-register (AL, R8D, …)
	Vector                  // SSE/AVX/AVX-512 vector (X/Y/Z)
	Mask                    // AVX-512 mask register (K)
	Float                   // arm64 floating-point register (F)
	VecARM                  // arm64 SIMD/vector register (V)
	VecSIMD                 // architecture-neutral SIMD/vector register (LoongArch LSX/LASX)
	Special                 // architecture-special register
)

// String returns a short label for the class.
func (c RegClass) String() string {
	switch c {
	case GPR:
		return "general-purpose"
	case GPRSub:
		return "sub-register"
	case Vector:
		return "vector"
	case Mask:
		return "mask"
	case Float:
		return "float"
	case VecARM:
		return "vector (arm64)"
	case VecSIMD:
		return "vector"
	case Special:
		return "special"
	default:
		return "register"
	}
}

// Register describes one architectural register.
type Register struct {
	Name  string
	Class RegClass
	Desc  string
}

// Instr describes one instruction mnemonic.
type Instr struct {
	Name    string
	Summary string
	// MinOps and MaxOps bound the operand count; -1 means "unknown/variable"
	// and disables the operand-count check for that instruction.
	MinOps int
	MaxOps int
}

// Table is the metadata for one architecture.
type Table struct {
	Arch      Arch
	regs      map[string]Register
	regList   []Register
	instrs    map[string]Instr
	instrList []Instr
}

func newTable(a Arch, regs []Register, instrs []Instr) *Table {
	t := &Table{
		Arch:      a,
		regs:      make(map[string]Register, len(regs)),
		regList:   regs,
		instrs:    make(map[string]Instr, len(instrs)),
		instrList: instrs,
	}
	for _, r := range regs {
		t.regs[strings.ToUpper(r.Name)] = r
	}
	for _, in := range instrs {
		t.instrs[strings.ToUpper(in.Name)] = in
	}
	return t
}

// IsRegister reports whether name is a register of this architecture.
func (t *Table) IsRegister(name string) bool {
	_, ok := t.regs[strings.ToUpper(name)]
	return ok
}

// Register returns the named register.
func (t *Table) Register(name string) (Register, bool) {
	r, ok := t.regs[strings.ToUpper(name)]
	return r, ok
}

// Registers returns all registers in definition order.
func (t *Table) Registers() []Register { return t.regList }

// Lookup returns the metadata for a mnemonic (case-insensitive).
func (t *Table) Lookup(mnemonic string) (Instr, bool) {
	key := strings.ToUpper(mnemonic)
	if in, ok := t.instrs[key]; ok {
		return in, true
	}
	// arm64 load/store instructions take a .P (post-index) or .W (pre-index)
	// addressing suffix that the assembler front-end strips; mirror that so the
	// base instruction is still recognised.
	if t.Arch == ARM64 {
		for _, suffix := range []string{".P", ".W"} {
			if base, ok := strings.CutSuffix(key, suffix); ok {
				if in, found := t.instrs[base]; found {
					return in, true
				}
			}
		}
	}
	// amd64 EVEX instructions take a .Z zeroing suffix (masking is written as
	// an explicit K operand rather than a suffix); strip it so the base
	// instruction is still recognised.
	if t.Arch == AMD64 {
		if base, ok := strings.CutSuffix(key, ".Z"); ok {
			if in, found := t.instrs[base]; found {
				return in, true
			}
		}
	}
	return Instr{}, false
}

// Instructions returns all instructions in definition order.
func (t *Table) Instructions() []Instr { return t.instrList }

// pseudoRegs are the Plan 9 pseudo-registers, valid on every architecture.
var pseudoRegs = map[string]string{
	"FP": "frame pointer: references function arguments and results",
	"SP": "stack pointer: the top of the local stack frame",
	"SB": "static base: references global symbols",
	"PC": "program counter",
}

// IsPseudoReg reports whether name is a Plan 9 pseudo-register.
func IsPseudoReg(name string) bool {
	_, ok := pseudoRegs[strings.ToUpper(name)]
	return ok
}

// PseudoRegDesc returns the description of a pseudo-register.
func PseudoRegDesc(name string) (string, bool) {
	d, ok := pseudoRegs[strings.ToUpper(name)]
	return d, ok
}

var (
	amd64Table   *Table
	arm64Table   *Table
	riscvTable   *Table
	loong64Table *Table
)

func init() {
	amd64Table = buildAMD64()
	arm64Table = buildARM64()
	riscvTable = buildRISCV()
	loong64Table = buildLOONG64()
}

// ForArch returns the table for a, or the amd64 table for Unknown so that
// callers always get a usable default.
func ForArch(a Arch) *Table {
	switch a {
	case ARM64:
		return arm64Table
	case RISCV:
		return riscvTable
	case LOONG64:
		return loong64Table
	default:
		return amd64Table
	}
}

// fixedArity lists the few instructions whose operand count is reliable on
// every architecture; relaxCounts leaves these untouched.
var fixedArity = map[string]bool{
	"RET": true, "NOP": true, "JMP": true, "CALL": true, "UNDEF": true,
}

// relaxCounts clears operand-count bounds for every instruction except the
// fixed-arity ones.  It is applied to architectures (arm64, riscv64, loong64)
// whose instructions have too many operand forms for a single fixed count to be
// reliable, so the operand-count check stays silent rather than guess.
func relaxCounts(instrs []Instr) []Instr {
	for i := range instrs {
		if !fixedArity[strings.ToUpper(instrs[i].Name)] {
			instrs[i].MinOps = -1
			instrs[i].MaxOps = -1
		}
	}
	return instrs
}

// mergedInstrs combines the common opcode list with an architecture-specific
// list (de-duplicated, common first), adds the curated entries those lists
// lack, and enriches the result with the curated summaries map.
func mergedInstrs(summaries map[string]Instr, nameSets ...[]string) []Instr {
	seen := make(map[string]bool)
	var names []string
	for _, set := range nameSets {
		for _, n := range set {
			if !seen[n] {
				seen[n] = true
				names = append(names, n)
			}
		}
	}
	// Curated entries the generated name sets lack belong in the table too.
	// The generated sets come from the toolchain's opcode tables and alias
	// lists, which do not carry every spelling the encoders accept: loong64
	// MOV and arm64 BR/BLR are accepted aliases with curated entries but no
	// generated name.  Appending the missing keys in sorted order keeps the
	// table deterministic whatever the map iteration order.
	var curatedOnly []string
	for n := range summaries {
		if !seen[n] {
			curatedOnly = append(curatedOnly, n)
		}
	}
	slices.Sort(curatedOnly)
	names = append(names, curatedOnly...)
	return buildInstrs(names, summaries)
}

// buildInstrs merges the complete generated instruction name list with a
// curated summaries map (keyed by upper-case mnemonic).  Instructions without a
// curated entry get an empty summary and an unknown operand count, which keeps
// the operand-count check silent for them.
func buildInstrs(names []string, summaries map[string]Instr) []Instr {
	out := make([]Instr, 0, len(names))
	for _, n := range names {
		if in, ok := summaries[strings.ToUpper(n)]; ok {
			in.Name = n
			out = append(out, in)
		} else {
			out = append(out, Instr{Name: n, MinOps: -1, MaxOps: -1})
		}
	}
	return out
}

// toMap converts a curated instruction slice into an upper-case-keyed map.
func toMap(list []Instr) map[string]Instr {
	m := make(map[string]Instr, len(list))
	for _, in := range list {
		m[strings.ToUpper(in.Name)] = in
	}
	return m
}
