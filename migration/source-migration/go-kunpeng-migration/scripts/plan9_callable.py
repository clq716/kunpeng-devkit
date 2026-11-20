"""Bind the single model-produced Go/ABI0 callable to its sealed integration symbol."""

from functools import lru_cache
import json
import os
from pathlib import Path
import re
import subprocess

from plan9_workspace import WorkspaceError

TEXT = re.compile(r"(?m)^[ \t]*TEXT\s+·(?P<symbol>[^\W\d]\w*)[ \t]*\(SB\)\s*,")
COMMENTS = re.compile(r"//[^\n]*|/\*.*?\*/", re.S)


@lru_cache(maxsize=128)
def declaration(source, go):
    # The pinned SDK parses its own syntax. Build the parser for the host, even
    # when the target assembler is cross-compiling.
    env = {k: v for k, v in os.environ.items() if k not in {"GOOS", "GOARCH", "GOEXPERIMENT"}}
    env.update(GO111MODULE="off", GOENV="off", GOWORK="off", GOTOOLCHAIN="local", GOPROXY="off",
               GOSUMDB="off", CGO_ENABLED="0", GOFLAGS="")
    parser = Path(__file__).with_name("plan9_go_declarations.go")
    try:
        p = subprocess.run([go, "run", str(parser), "--kernel-declaration"], env=env, input=source.encode(),
                           capture_output=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise WorkspaceError("Locked Go could not parse the kernel declaration: " + str(exc)) from exc
    if p.returncode:
        raise WorkspaceError("Kernel Go declaration: " + p.stderr.decode(errors="replace").strip())
    return json.loads(p.stdout)


def check_indexed_displacements(code):
    # ARM64 register-offset loads/stores cannot also encode an immediate offset.
    # Older Go assemblers accept the spelling and silently discard that offset.
    register = r"(?:R(?:[0-9]+|SP)|SP)"
    address = re.compile(r"(?<![\w·])([-+]?(?:0[xX][0-9a-fA-F]+|[0-9]+))\s*"
                         + rf"\(\s*{register}\s*\)\s*\(\s*R[0-9]+[^()\n]*\)")
    for match in address.finditer(code):
        digits = match[1].lstrip("+-")
        if int(digits, 16 if digits.lower().startswith("0x") else 10):
            raise WorkspaceError(f"ARM64 indexed address {match[0]} has a nonzero displacement. "
                                 "Apply the displacement to a separate base register before indexing")


def check_frame_operands(code, decl):
    offsets = decl["frame_offsets"]
    roots = decl["frame_roots"] or []
    # The native package vet resolves aggregate fields and preprocessor names.
    macros = set(re.findall(r"(?m)^\s*#\s*define\s+(\w+)", code))
    code = re.sub(r"(?m)^[ \t]*#.*$", "", code)
    operand = r"(?<![\w·])([^\W\d]\w*)\s*([+-]\s*(?:0[xX][a-fA-F0-9]+|[0-9]+))?\s*\(FP\)"
    for match in re.finditer(operand, code):
        # An unresolved symbolic displacement belongs to the assembler.
        if code[:match.start()].rstrip().endswith(("+", "-", "*", "/")):
            continue
        name = match[1]
        raw = re.sub(r"\s+", "", match[2] or "0")
        digits = raw.lstrip("+-")
        radix = 16 if digits.lower().startswith("0x") else 8 if len(digits) > 1 and digits.startswith("0") else 10
        offset = int(raw, radix)
        if name in macros or (name == "argframe" and offset == 0):
            continue
        hint = next((f"{n}+{off}(FP)" for n, off in offsets.items() if off == offset), None)
        if name not in roots and not any(name.startswith(root + "_") for root in roots):
            raise WorkspaceError(f"Unknown ABI0 frame operand {match[0]} for {decl['name']}. "
                                 + ("The Go declaration binds this offset to " + hint if hint else
                                    "Declared arguments and results: " + ", ".join(roots)))
        if name in offsets and offset != offsets[name]:
            raise WorkspaceError(f"Incorrect ABI0 frame offset for {name} in {decl['name']}: "
                                 f"use {name}+{offsets[name]}(FP), got {match[0]}")


def bind_callable(asm, go_source, package, symbol, go, *, source_symbol=None, check_frame=False):
    code = COMMENTS.sub(lambda m: re.sub(r"[^\n]", " ", m[0]), asm)
    check_indexed_displacements(code)
    head = list(TEXT.finditer(code))
    if len(head) != 1 or len(re.findall(r"(?m)^[ \t]*TEXT\b", code)) != 1:
        raise WorkspaceError(f"Expected exactly one local ARM64 TEXT for the planned callable {symbol}")
    decl = declaration(go_source, go)
    name = head[0]["symbol"]
    if decl["package"] != package or decl["name"] != name or name not in {symbol, source_symbol}:
        raise WorkspaceError(f"Planned {package}.{symbol}; received TEXT {name} and Go {decl['package']}.{decl['name']}. "
                             "Return the planned symbol in both declarations")
    if check_frame:
        check_frame_operands(code, decl)
    if name == symbol:
        return asm, go_source, name
    if decl["other_references"] or len(re.findall(r"·" + re.escape(name) + r"(?!\w)", code)) != 1:
        raise WorkspaceError(f"Kernel source also references {name}; return the exact planned symbol {symbol}")
    start, end = head[0].span("symbol")
    data = go_source.encode()
    return (asm[:start] + symbol + asm[end:],
            (data[:decl["start"]] + symbol.encode() + data[decl["end"]:]).decode(), name)
