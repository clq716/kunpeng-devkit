#!/usr/bin/env python3
"""还原验证：输出允许与原实现不同的入口（压缩、编码一类），验证输出能否由标准库还原成输入。

逐字节对拍不适用时，由包内测试完成“编码、用标准库解码、与输入比较”，本模块核实这个测试可以作数：
1. 解码包属于 Go 标准库，且测试确实调用了它的解码函数。被迁移的解码器可能与编码器犯同样的错误，两边互相抵消；
2. 测试在候选上实际执行并通过，跳过不算；
3. 把候选汇编换成不做任何事的实现后，测试必须失败。仍然通过说明测试没有走到该入口，或结果不影响还原。

证明范围是输出能还原。压缩率、输出字节和耗时都不在内，由性能对比和基准另行核对。
由 `go_oracle.py verify --round-trip <测试> <标准库包> <依据>` 调用。
"""

from __future__ import annotations

import json
from pathlib import Path
import re
import sys
from typing import Any, Callable, Dict, List, Sequence, Tuple

sys.dont_write_bytecode = True
_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

from script_common import atomic_write_json, classify_go_infra_error  # noqa: E402

LIMITS = "the decoded output equals the input; compression ratio, output bytes and speed are not covered"
# 空实现可能让调用方空转，按正常耗时的倍数限时。
STUB_MIN_TIMEOUT, STUB_SLOWDOWN = 60, 10
_TEST = re.compile(r"^Test\w*$")
_SITE = re.compile(r"([\w@.+/-]+\.(?:go|s|c|h|md|txt)):(\d+)")
# 函数体写在一行里，或到行首的右花括号为止（gofmt 的格式）。
_FUNCTION = re.compile(r"^func (?:\([^)\n]*\) )?(\w+)[(\[](?:[^\n]*\}[ \t]*$|.*?^\})", re.M | re.S)
_IMPORT = re.compile(r'^\s*(?:import\s+)?(?:([\w.]+)\s+)?"([^"]+)"\s*$', re.M)
_DECODES = re.compile(r"Reader|Decod|Unmarshal|Uncompress|Decompress|Parse|Open")
_SIGNAL = re.compile(r"\bSIG(?:ILL|SEGV|BUS|TRAP)\b|segmentation violation|illegal instruction|fatal error:")
Run = Callable[[str, List[str], int], Tuple[Dict[str, Any], str]]


def _sites(tree: Path, evidence: str) -> List[str]:
    """依据里指向项目内现有代码行的位置。"""
    found = []
    for name, number in _SITE.findall(evidence):
        path = (tree / name).resolve()
        if path.is_relative_to(tree) and path.is_file() and 0 < int(number) <= len(path.read_text(encoding="utf-8", errors="ignore").splitlines()):
            found.append(f"{name}:{number}")
    return found


def _decoder_calls(files: Sequence[Path], test: str, decoder: str) -> List[str]:
    """测试函数及其调用的测试辅助函数里，对解码包的解码类引用。只跟随测试文件里的函数。"""
    bodies: Dict[str, List[Tuple[str, str]]] = {}
    for path in files:
        text = path.read_text(encoding="utf-8")
        alias = next((name or target.rsplit("/", 1)[-1] for name, target in _IMPORT.findall(text) if target == decoder), "")
        for match in _FUNCTION.finditer(text):
            bodies.setdefault(match[1], []).append((match[0], alias))
    if test not in bodies:
        raise ValueError(f"--round-trip: no test file of this package declares func {test}; write the test first, "
                         "assets/plan9-arm64/tests/round_trip_test.go.tmpl is a starting point")
    waiting, seen, calls = [test], set(), set()
    while waiting:
        name = waiting.pop()
        if name in seen:
            continue
        seen.add(name)
        for body, alias in bodies.get(name, []):
            waiting += [word for word in set(re.findall(r"\b\w+\b", body)) if word in bodies]
            if alias:
                calls |= {alias + item for item in re.findall(rf"\b{re.escape(alias)}((?:\.\w+)+)", body)}
    return sorted(call for call in calls if _DECODES.search(call))


def _declaration(text: str, entry: str) -> Tuple[int, int, str]:
    """无体声明连同上方编译指示的范围，以及去掉指示后的签名文本。"""
    match = re.search(rf"^func {re.escape(entry)}\(", text, re.M)
    if not match:
        return -1, -1, ""
    depth, end = 0, match.end() - 1
    while end < len(text):
        depth += {"(": 1, ")": -1}.get(text[end], 0)
        if text[end] == "\n" and depth == 0:
            break
        end += 1
    signature = re.sub(r"\s*//[^\n]*$", "", text[match.start():end]).rstrip()
    if signature.endswith("{") or signature.endswith("}"):
        return -1, -1, ""
    start = match.start()
    while start and (line := text[text.rfind("\n", 0, start - 1) + 1:start]).startswith("//go:"):
        start -= len(line)
    return start, end, signature


def _stub(tree: Path, go_files: Sequence[Path], asm_files: Sequence[str], entry: str, body: str, out_dir: Path, stem: str) -> Path:
    """写出把入口换成 Go 实现的 overlay：删掉它的 TEXT，在原声明处给出函数体。项目文件不变。"""
    replaced = {}
    section = re.compile(rf"^TEXT\s+·{re.escape(entry)}(?:<\w+>)?\(SB\).*?(?=^(?:TEXT|DATA|GLOBL|#)|\Z)", re.M | re.S)
    for name in asm_files:
        text = (tree / name).read_text(encoding="utf-8") if name.endswith(".s") else ""
        if section.search(text):
            path = out_dir / f"{stem}.stub.s"
            path.write_text(section.sub("", text), encoding="utf-8")
            replaced[str(tree / name)] = str(path)
    for source in go_files:
        text = source.read_text(encoding="utf-8")
        start, end, signature = _declaration(text, entry)
        if signature:
            path = out_dir / f"{stem}.stub.go"
            path.write_text(f"{text[:start]}{signature} {{\n{body}\n}}\n{text[end:]}", encoding="utf-8")
            replaced[str(source)] = str(path)
    if len(replaced) != 2:
        raise ValueError(f"--round-trip needs --asm-file with the TEXT of {entry} and one Go file of the build that declares it without a body")
    overlay = out_dir / f"{stem}.stub.json"
    atomic_write_json(overlay, {"Replace": replaced})
    return overlay


def verify_round_trip(
    requests: Sequence[Sequence[str]], *, tree: Path, package_dir: Path, pkg_arg: str, tag_args: Sequence[str], entry: str,
    asm_files: Sequence[str], out_dir: Path, stem: str, timeout: int, run: Run,
) -> Tuple[Dict[str, Any], Dict[str, Any], Dict[str, Any]]:
    """执行还原验证，返回结论、步骤记录与依据。测试或依据不合格时报错，不计入候选的失败次数。"""
    listed, output = run("round-trip-list", ["list", *tag_args, "-json=GoFiles,TestGoFiles,XTestGoFiles", pkg_arg], timeout)
    if not listed["passed"]:
        raise ValueError(f"cannot list the package: {output.strip()[-600:]}")
    files = json.loads(output[output.index("{"):])
    test_files = [package_dir / name for kind in ("TestGoFiles", "XTestGoFiles") for name in files.get(kind) or []]
    checks = []
    for test, decoder, evidence in requests:
        if not _TEST.match(test):
            raise ValueError(f"--round-trip needs the name of a Go test function: {test!r}")
        sites = _sites(tree, evidence)
        if not sites:
            raise ValueError("--round-trip needs the reason why the output may differ from the original, naming the code that shows it "
                             f"as project-relative file:line: {evidence!r}")
        step, output = run("round-trip-decoder", ["list", "-f", "{{.Standard}}", decoder], timeout)
        if not step["passed"] or output.strip().splitlines()[-1:] != ["true"]:
            raise ValueError(f"--round-trip: {decoder} is not a Go standard library package; a decoder that was migrated too can hide the same mistake")
        calls = _decoder_calls(test_files, test, decoder)
        if not calls:
            raise ValueError(f"--round-trip: {test} does not decode with {decoder}")
        checks.append({"test": test, "decoder": decoder, "decoder_calls": calls, "reason": evidence, "sites": sites})
    tests = sorted({check["test"] for check in checks})
    command = ["test", "-count=1", "-v", "-run", f"^({'|'.join(tests)})$", *tag_args]
    extra: Dict[str, Any] = {"round_trip": checks, "limits": LIMITS}

    step, output = run("round-trip", [*command, f"-timeout={timeout}s", pkg_arg], timeout + 30)
    if not step["passed"]:
        infra = step.get("error_kind") or classify_go_infra_error(output, timed_out=bool(step.get("timed_out")))
        status = ("environment" if infra else "timed-out" if step.get("timed_out") else "build-failed" if "[build failed]" in output or "[setup failed]" in output
                  else "crashed" if _SIGNAL.search(output) else "mismatch")
        return {"status": status, "result": None, **({"error_kind": infra} if infra else {}), "reason": output.strip()[-1500:]}, step, extra
    skipped = [test for test in tests if not re.search(rf"^--- PASS: {test} ", output, re.M)]
    if skipped:
        raise ValueError(f"--round-trip: {', '.join(skipped)} did not run to the end on this machine (skipped or not selected)")

    limit = max(STUB_MIN_TIMEOUT, int(step.get("elapsed_s") or 0) * STUB_SLOWDOWN)
    go_files = [package_dir / name for name in files.get("GoFiles") or []]

    def stubbed(name: str, body: str) -> Tuple[Dict[str, Any], str]:
        overlay = _stub(tree, go_files, asm_files, entry, body, out_dir, stem)
        done, text = run(name, [*command, "-vet=off", "-overlay", str(overlay), f"-timeout={limit}s", pkg_arg], limit + 30)
        if "[build failed]" in text or "[setup failed]" in text or done.get("error_kind"):
            raise ValueError(f"--round-trip: the build with an empty {entry} failed: {text.strip()[-600:]}")
        return done, text

    empty, _ = stubbed("round-trip-empty", '\tdefer func() { _ = recover() }()\n\tpanic("empty implementation")')
    if empty["passed"]:
        reached, _ = stubbed("round-trip-reach", '\tpanic("reached")')
        raise ValueError(f"--round-trip: {', '.join(tests)} also passes when {entry} does nothing, so it proves nothing about this entry: "
                         + ("the test never calls it; choose inputs or an encoder setting that does" if reached["passed"]
                            else "the test calls it but the result does not depend on it; check its output directly"))
    extra["empty_implementation"] = {"rejected": True, "step": empty}
    return {"status": "passed", "result": None, "reason": ""}, step, extra
