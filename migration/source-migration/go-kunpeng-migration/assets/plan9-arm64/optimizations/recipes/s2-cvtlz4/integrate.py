#!/usr/bin/env python3
"""Integrate the s2-cvtlz4 recipe into a klauspost/compress tree.

Usage: integrate.py <tree>/s2 <composed-variant-dir>

Steps (idempotent; every anchor edit is checked — a missed anchor is an
error, never a silent no-op):
  1. copy the composed variant files (<name>_arm64.s / _arm64.go) into s2/
     and generate cvtlz4_fallback_arm64.go (gen_mirror.py on the tree's own
     lz4convert.go / lz4sconvert.go: the Go loops for a dst inside src)
  2. emit_go_arm64.go: drop the four cvtLZ4* panic stubs the kernels replace
  3. encode_arm64.go: open the converters' asm gate (lz4convert.go /
     lz4sconvert.go test hasAmd64Asm); KP_CVTGO=1 closes it for attribution
"""
import pathlib
import shutil
import subprocess
import sys

STUBS_FIRST = "// cvtLZ4* assembly stubs: no arm64 implementation; hasAmd64Asm stays false\n"
STUBS_LAST = 'panic("cvtLZ4sBlockSnappyAsm should be unreachable")'
GATE_OLD = "const hasAmd64Asm = false\n"
GATE_NEW = """// The LZ4/LZ4s -> S2/Snappy converters (lz4convert.go, lz4sconvert.go) gate
// their asm path on this name. arm64 carries the same four kernels (the
// s2-cvtlz4 recipe), so the gate is open here too; KP_CVTGO=1 closes it.
var hasAmd64Asm = os.Getenv("KP_CVTGO") == ""
"""
IMPORT_OLD = '\nimport "github.com/klauspost/compress/internal/race"\n'
IMPORT_NEW = '\nimport (\n\t"os"\n\n\t"github.com/klauspost/compress/internal/race"\n)\n'


def drop_stubs(path):
    text = path.read_text()
    if "cvtLZ4BlockAsm should be unreachable" not in text:
        return False
    start = text.find(STUBS_FIRST)
    if start < 0:
        sys.exit("integrate: emit_go_arm64.go: stub block start not found")
    last = text.find(STUBS_LAST, start)
    if last < 0:
        sys.exit("integrate: emit_go_arm64.go: stub block end not found")
    end = text.index("}\n", last) + 2
    path.write_text(text[:start].rstrip("\n") + "\n" + text[end:])
    return True


def open_gate(path):
    text = path.read_text()
    if "KP_CVTGO" in text:
        return False
    if text.count(GATE_OLD) != 1:
        sys.exit("integrate: encode_arm64.go: hasAmd64Asm declaration not found exactly once")
    if text.count(IMPORT_OLD) != 1:
        sys.exit("integrate: encode_arm64.go: import block not in the expected shape")
    text = text.replace(GATE_OLD, GATE_NEW).replace(IMPORT_OLD, IMPORT_NEW)
    path.write_text(text)
    return True


def main():
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    s2, composed = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2])
    copied = 0
    for src in sorted(composed.iterdir()):
        if src.name.endswith("_arm64.s") or src.name.endswith("_arm64.go"):
            shutil.copyfile(src, s2 / src.name)
            copied += 1
    if copied != 8:
        sys.exit(f"integrate: expected 8 composed files in {composed}, copied {copied}")
    print(f"copied {copied} composed files into {s2}")
    gen = pathlib.Path(__file__).resolve().parent / "gen_mirror.py"
    fallback = subprocess.run([sys.executable, str(gen), str(s2)], capture_output=True, text=True, check=True).stdout
    target = s2 / "cvtlz4_fallback_arm64.go"
    target.write_text(fallback)
    subprocess.run(["gofmt", "-w", str(target)], check=True)  # formatting only: derived verbatim
    print(f"generated {s2 / 'cvtlz4_fallback_arm64.go'} from the tree's converter sources")
    print("emit_go_arm64.go: stubs", "removed" if drop_stubs(s2 / "emit_go_arm64.go") else "already absent")
    print("encode_arm64.go: asm gate", "opened" if open_gate(s2 / "encode_arm64.go") else "already open")


if __name__ == "__main__":
    main()
