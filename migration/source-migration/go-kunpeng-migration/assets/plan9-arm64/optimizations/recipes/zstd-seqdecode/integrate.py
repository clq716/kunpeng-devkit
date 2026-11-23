#!/usr/bin/env python3
"""Integrate the zstd-seqdecode recipe into a klauspost/compress tree.

Usage: integrate.py <tree>/zstd <composed-variant-dir>

Steps (idempotent; every anchor is checked — a missed anchor is an error,
never a silent no-op):
  1. copy the composed variant files (sd1_arm64.s / sd1_arm64.go) into the
     zstd package as seqdec_arm64.s / seqdec_arm64.go, plus the differential
     test (seqdec_diff_test.go) shipped in the composed dir
  2. seqdec_generic.go: split decode into decode (a hook dispatch) and
     decodeGo (the verbatim Go loop: the differential oracle and the
     non-arm64 fallback), and declare the hook variable

The arm64 wrapper registers itself in the hook via init(); other arches
(and KP_SEQDECODE=go) keep the pure-Go loop — the hook stays nil.
"""
import pathlib
import shutil
import sys

SPLIT_OLD = """// decode sequences from the stream without the provided history.
func (s *sequenceDecs) decode(seqs []seqVals) error {
	br := s.br

	// Grab full sizes tables, to avoid bounds checks.
	llTable, mlTable, ofTable := s.litLengths.fse.dt[:maxTablesize], s.matchLengths.fse.dt[:maxTablesize], s.offsets.fse.dt[:maxTablesize]
	llState, mlState, ofState := s.litLengths.state.state, s.matchLengths.state.state, s.offsets.state.state
	s.seqSize = 0
	litRemain := len(s.literals)
"""

SPLIT_NEW = """// decodeAsmHook lets an arch (arm64: seqdec_arm64.go) take over the
// sequence decoding while keeping this file buildable everywhere: nil leaves
// the pure-Go loop in charge.
var decodeAsmHook func(s *sequenceDecs, seqs []seqVals) error

// decode sequences from the stream without the provided history.
func (s *sequenceDecs) decode(seqs []seqVals) error {
	if decodeAsmHook != nil {
		return decodeAsmHook(s, seqs)
	}
	return s.decodeGo(seqs)
}

// decodeGo is the pure-Go decode loop: the reference the arm64 kernel
// (sequenceDecsDecodeArm64) is held against, and the fallback elsewhere.
func (s *sequenceDecs) decodeGo(seqs []seqVals) error {
	br := s.br

	// Grab full sizes tables, to avoid bounds checks.
	llTable, mlTable, ofTable := s.litLengths.fse.dt[:maxTablesize], s.matchLengths.fse.dt[:maxTablesize], s.offsets.fse.dt[:maxTablesize]
	llState, mlState, ofState := s.litLengths.state.state, s.matchLengths.state.state, s.offsets.state.state
	s.seqSize = 0
	litRemain := len(s.literals)
"""


def main():
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    zstd = pathlib.Path(sys.argv[1])
    composed = pathlib.Path(sys.argv[2])

    generic = zstd / "seqdec_generic.go"
    if not generic.is_file():
        sys.exit("integrate: seqdec_generic.go not found — is this the zstd package?")

    # 1. composed files in, fixed names out
    asm_files = sorted(composed.glob("*_arm64.s"))
    go_files = sorted(composed.glob("*_arm64.go"))
    if not asm_files or not go_files:
        sys.exit(f"integrate: composed dir {composed} has no *_arm64.s/_arm64.go")
    for src, dst in [(asm_files[0], "seqdec_arm64.s"), (go_files[0], "seqdec_arm64.go")]:
        shutil.copyfile(src, zstd / dst)
        print(f"{dst}: copied from {src.name}")
    diff = composed / "seqdec_diff_test.go"
    if diff.is_file():
        shutil.copyfile(diff, zstd / "seqdec_diff_test.go")
        print("seqdec_diff_test.go: copied")

    # 2. split decode() into the hook dispatch + decodeGo
    text = generic.read_text()
    if SPLIT_NEW in text:
        print("seqdec_generic.go: decode split already present")
        return
    if text.count(SPLIT_OLD) != 1:
        sys.exit("integrate: decode() anchor not found exactly once")
    if "decodeAsmHook" in text or "decodeGo" in text:
        sys.exit("integrate: seqdec_generic.go already carries a hook/decodeGo variant")
    generic.write_text(text.replace(SPLIT_OLD, SPLIT_NEW))
    print("seqdec_generic.go: decode split into decode + decodeGo (hook dispatch)")


if __name__ == "__main__":
    main()
