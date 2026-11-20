#!/usr/bin/env python3
"""Audit WORD $0x... rows in arm64 assembly artifacts.

Every WORD row must either (a) sit in the SVE encoding space (0x1E000000
mask, same gate as emit) or (b) be whitelisted as a reviewed scalar form.
Manual encodings that pass neither are flagged for the encode pipeline.

Usage:
  python3 -B plan9_word_audit.py <file-or-dir> [...]
"""

import re
import sys
from pathlib import Path

SVE_GATE = lambda w: (w & 0x1E000000) == 0x04000000
WORD_RE = re.compile(r"^\s*WORD\s+\$(0x[0-9a-fA-F]+)\b\s*(?://\s*(.*))?$")

# Reviewed scalar/system WORD encodings outside the SVE domain.
# Each entry requires independent encoding verification (gcc/clang + go tool
# asm cross-check) and a Go-assembler mnemonic-gap confirmation; see
# go116-word-encoding.md §3 for the encoding provenance table.
REVIEWED_WORDS = {
    0xD50B7520,  # IC IVAU (x0): instruction cache maintenance by VA to PoU.
                 # Go arm64 assembler lacks the mnemonic (SPOP enum gap).
                 # Verified: clang -c (gomonkey migration, 2026-11-25).
}


def word_ok(word):
    """SVE encoding space or a reviewed scalar/system encoding."""
    return SVE_GATE(word) or word in REVIEWED_WORDS


def audit_text(text, label):
    """In-process gate for generated candidates: flag unreviewed WORD rows."""
    flagged = []
    for lineno, line in enumerate(text.splitlines(), 1):
        if match := WORD_RE.match(line):
            word = int(match[1], 16)
            if not word_ok(word):
                flagged.append((lineno, word))
    if flagged:
        rows = ", ".join(f"line {n}: {w:#010x}" for n, w in flagged)
        raise ValueError(f"{label}: unreviewed WORD word(s) not routed through plan9_sve_syntax: {rows}")
    return flagged


def audit_file(path):
    rows, flagged = [], []
    for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if match := WORD_RE.match(line):
            word = int(match[1], 16)
            comment = (match[2] or "").strip()
            domain = "sve" if SVE_GATE(word) else "reviewed" if word in REVIEWED_WORDS else "unreviewed"
            rows.append((lineno, word, domain, comment))
            if domain == "unreviewed":
                flagged.append((lineno, word, comment))
    return rows, flagged


def main():
    targets = [Path(a) for a in sys.argv[1:]]
    if not targets:
        sys.exit("usage: plan9_word_audit.py <file-or-dir> [...]")
    files = []
    for t in targets:
        if t.is_dir():
            files.extend(sorted(t.rglob("*.s")))
        else:
            files.append(t)
    total, flagged_all = 0, []
    for f in files:
        rows, flagged = audit_file(f)
        total += len(rows)
        for lineno, word, comment in flagged:
            flagged_all.append((str(f), lineno, word, comment))
    print(f"audited {len(files)} file(s), {total} WORD row(s)")
    if flagged_all:
        for f, lineno, word, comment in flagged_all:
            print(f"  FLAG {f}:{lineno} word={word:#010x} unreviewed // {comment}")
        print(f"  -> {len(flagged_all)} unreviewed WORD row(s): "
              "route through plan9_sve_syntax, extend REVIEWED_WORDS with verified encodings, or re-encode via the pipeline")
        return 1
    print("all WORD rows reviewed (SVE domain or whitelisted scalar/system encodings)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
