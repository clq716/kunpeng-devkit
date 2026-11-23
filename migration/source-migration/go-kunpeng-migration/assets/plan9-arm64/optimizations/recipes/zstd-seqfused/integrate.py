#!/usr/bin/env python3
"""Integrate the zstd-seqfused recipe into a klauspost/compress tree.

Usage: integrate.py <tree>/zstd

Source edits, all idempotent and anchor-checked (a missed anchor is an
error, never a silent no-op):
  seqdec.go          split decodeSync into decodeSync + decodeSyncGo, so the
                     pure-Go fused loop can be called on its own (shadow
                     oracle) while decodeSync keeps its exact behaviour
  seqdec_generic.go  drop the decodeSyncSimple stub; the arm64 wrapper owns
                     the function (same ownership as seqdec_amd64.go)

Assumes the composed files are already in place:
  seqfused_arm64.s, seqfused_arm64_decl.go, seqfused_diff_test.go
"""
import pathlib
import sys


def replace_once(text, old, new, what):
    """Apply new for old exactly once; a no-op only if new is already in."""
    if new in text:
        return text, False
    n = text.count(old)
    if n != 1:
        sys.exit(f"integrate: {what}: anchor found {n} times (want 1)")
    return text.replace(old, new), True


SPLIT_OLD = """func (s *sequenceDecs) decodeSync(hist []byte) error {
	supported, err := s.decodeSyncSimple(hist)
	if supported {
		return err
	}

	br := s.br
	seqs := s.nSeqs
	startSize := len(s.out)
"""

SPLIT_NEW = """func (s *sequenceDecs) decodeSync(hist []byte) error {
	supported, err := s.decodeSyncSimple(hist)
	if supported {
		return err
	}
	return s.decodeSyncGo(hist)
}

// decodeSyncGo is the pure-Go fused decode+execute loop: the reference the
// arm64 fused kernel (sequenceDecsDecodeSyncArm64) is held against.
func (s *sequenceDecs) decodeSyncGo(hist []byte) error {
	br := s.br
	seqs := s.nSeqs
	startSize := len(s.out)
"""

STUB = """// decode sequences from the stream with the provided history but without dictionary.
func (s *sequenceDecs) decodeSyncSimple(hist []byte) (bool, error) {
	return false, nil
}

"""


def main():
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    zstd = pathlib.Path(sys.argv[1])

    p = zstd / "seqdec.go"
    text, changed = replace_once(p.read_text(), SPLIT_OLD, SPLIT_NEW, "seqdec.go decodeSync split")
    if changed:
        p.write_text(text)
    print(f"seqdec.go: decodeSync split {'applied' if changed else 'already present'}")

    p = zstd / "seqdec_generic.go"
    text = p.read_text()
    if STUB in text:
        if (zstd / "seqdec_amd64.go").exists() and "func (s *sequenceDecs) decodeSyncSimple" not in (
                zstd / "seqfused_arm64_decl.go").read_text():
            sys.exit("integrate: seqfused_arm64_decl.go does not define decodeSyncSimple")
        p.write_text(text.replace(STUB, ""))
        print("seqdec_generic.go: decodeSyncSimple stub removed")
    else:
        print("seqdec_generic.go: stub already absent")


if __name__ == "__main__":
    main()
