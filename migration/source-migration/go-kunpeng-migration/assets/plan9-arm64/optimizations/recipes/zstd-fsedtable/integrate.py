#!/usr/bin/env python3
"""Integrate the zstd-fsedtable recipe into a klauspost/compress tree.

Usage: integrate.py <tree>/zstd <composed-variant-dir>

Steps (idempotent; every anchor is checked — a missed anchor is an error,
never a silent no-op):
  1. copy the composed variant files (bt1_arm64.s / bt1_arm64.go) into the
     zstd package as fse_decoder_arm64.s / fse_decoder_arm64.go, plus the
     differential test (fsedtable_diff_test.go) shipped in the composed dir
  2. fse_decoder_generic.go: split buildDtable into buildDtable (a hook
     dispatch) and buildDtableGo (the verbatim Go loop: the differential
     oracle and the non-arm64 fallback), and declare the hook variable

The arm64 wrapper registers itself in the hook via init(); other arches
(and KP_BUILDDTABLE=go) keep the pure-Go loop — the hook stays nil.
"""
import pathlib
import shutil
import sys

SPLIT_OLD = """// buildDtable will build the decoding table.
func (s *fseDecoder) buildDtable() error {
	tableSize := uint32(1 << s.actualTableLog)
"""

SPLIT_NEW = """// buildDtableAsmHook lets an arch (arm64: fse_decoder_arm64.go) take over
// the table construction while keeping this file buildable everywhere: nil
// leaves the pure-Go loop in charge.
var buildDtableAsmHook func(s *fseDecoder) error

// buildDtable will build the decoding table.
func (s *fseDecoder) buildDtable() error {
	if buildDtableAsmHook != nil {
		return buildDtableAsmHook(s)
	}
	return s.buildDtableGo()
}

// buildDtableGo is the pure-Go table construction: the reference the arm64
// kernel (buildDtableArm64) is held against, and the fallback elsewhere.
func (s *fseDecoder) buildDtableGo() error {
	tableSize := uint32(1 << s.actualTableLog)
"""


def main():
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    zstd = pathlib.Path(sys.argv[1])
    composed = pathlib.Path(sys.argv[2])

    generic = zstd / "fse_decoder_generic.go"
    if not generic.is_file():
        sys.exit("integrate: fse_decoder_generic.go not found — is this the zstd package?")

    # 1. composed files in, fixed names out
    asm_files = sorted(composed.glob("*_arm64.s"))
    go_files = sorted(composed.glob("*_arm64.go"))
    if not asm_files or not go_files:
        sys.exit(f"integrate: composed dir {composed} has no *_arm64.s/_arm64.go")
    for src, dst in [(asm_files[0], "fse_decoder_arm64.s"), (go_files[0], "fse_decoder_arm64.go")]:
        shutil.copyfile(src, zstd / dst)
        print(f"{dst}: copied from {src.name}")
    diff = composed / "fsedtable_diff_test.go"
    if diff.is_file():
        shutil.copyfile(diff, zstd / "fsedtable_diff_test.go")
        print("fsedtable_diff_test.go: copied")

    # 2. split buildDtable() into the hook dispatch + buildDtableGo
    text = generic.read_text()
    if SPLIT_NEW in text:
        print("fse_decoder_generic.go: buildDtable split already present")
        return
    if text.count(SPLIT_OLD) != 1:
        sys.exit("integrate: buildDtable() anchor not found exactly once")
    if "buildDtableAsmHook" in text or "buildDtableGo" in text:
        sys.exit("integrate: fse_decoder_generic.go already carries a hook/buildDtableGo variant")
    generic.write_text(text.replace(SPLIT_OLD, SPLIT_NEW))
    print("fse_decoder_generic.go: buildDtable split into buildDtable + buildDtableGo (hook dispatch)")


if __name__ == "__main__":
    main()
