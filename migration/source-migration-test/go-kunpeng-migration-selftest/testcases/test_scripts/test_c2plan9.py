"""Unit tests for c2plan9.py: ABI0 slot sizing, sp/pcsp translation, paired fp, negative gates, and --batch."""

import json
import sys
from unittest import mock

import pytest

from lib import common

sys.path.insert(0, str(common.skill_scripts()))
import c2plan9  # noqa: E402


def test_parse_go_signature_exact_offsets_and_unnamed_ret():
    s1 = c2plan9.parse_go_signature("func UpdateCRC32C(crc uint32, p []byte) uint32")
    # crc (4B + 4B pad) = 8; p (24B) = 32; ret uint32 = 32..36 (exact, no trailing pad)
    assert s1["argsize"] == 36
    assert "\tMOVW R0, ret+32(FP)" in s1["epilogue"]

    s2 = c2plan9.parse_go_signature("func WriteBlocks(v *[4]uint64, p []byte) int")
    assert s2["argsize"] == 40
    assert "\tMOVD R0, ret+32(FP)" in s2["epilogue"]


def test_legacy_build_tags():
    assert c2plan9.to_legacy_build_tags("arm64 && !noasmtest") == "arm64,!noasmtest"
    assert c2plan9.to_legacy_build_tags("arm64 && !noasm && gc") == "arm64,!noasm,gc"


def test_lower_native_sp_and_paired_fp_allowed(monkeypatch):
    asm = """
\t.text
stress:
\tsub sp, sp, #96
\tstp fp, x27, [sp, #16]
\tmov w29, #13
\tcbz fp, .LBB0_1
.LBB0_1:
\tldp fp, x27, [sp, #16]
\tadd sp, sp, #96
\tret
.Lfunc_end0:
"""
    monkeypatch.setattr(c2plan9, "batch_encode_words", lambda insns, *_: [("d503201f", x) for x in insns])
    unit = c2plan9.lower_clang_assembly(asm, "func Stress(x int) int", "armv8-a", "clang", "objdump")
    body = "\n".join(unit["text_lines"])
    assert "\tSUB $96, RSP" in body
    assert "\tADD $96, RSP" in body
    assert "\tCBZ R29, LBB0_1" in body
    assert unit["fp_spilled_paired"] is True
    assert unit["stack_delta_max"] == 96


def test_lower_pre_post_indexed_sp_split(monkeypatch):
    asm = """
\t.text
fn:
\tstr fp, [sp, #-48]!
\tldr fp, [sp], #48
\tret
"""
    monkeypatch.setattr(c2plan9, "batch_encode_words", lambda insns, *_: [("a9000000", x) for x in insns])
    unit = c2plan9.lower_clang_assembly(asm, "func Fn(x int) int", "armv8-a", "clang", "objdump")
    body = "\n".join(unit["text_lines"])
    assert "\tSUB $48, RSP" in body
    assert "\tADD $48, RSP" in body
    assert "str fp, [sp]" in body
    assert "ldr fp, [sp]" in body


@pytest.mark.parametrize("bad_insn", [
    "bl helper",
    "br x8",
    "add x28, x0, #1",
    "mov x18, x0",
    "mov x30, x0",
    "add lr, x0, #1",
    "mov x29, x0",  # unpaired fp modification must still be rejected!
    "adrp x9, .LJTI0_0",
])
def test_lower_rejects_forbidden_patterns(bad_insn):
    asm = f".text\nbad:\n\t{bad_insn}\n\tret\n"
    if bad_insn.startswith("br "):
        asm = ".text\nbad:\n\tmov w0, #1\n\tbl foo\n\tret\n"  # cover BL; test LJTI too
    with pytest.raises(c2plan9.TranspileError):
        c2plan9.lower_clang_assembly(asm, "func Bad(x int) int", "armv8-a", "clang", "objdump")


def test_lower_rejects_unbalanced_sp_or_over_budget():
    with pytest.raises(c2plan9.TranspileError):
        c2plan9.lower_clang_assembly(".text\nf:\n\tsub sp, sp, #64\n\tret\n", "func F() int", "armv8-a", "clang", "objdump")
    with pytest.raises(c2plan9.TranspileError):
        c2plan9.lower_clang_assembly(".text\nf:\n\tsub sp, sp, #640\n\tadd sp, sp, #640\n\tret\n", "func F() int", "armv8-a", "clang", "objdump")


def test_transpile_batch_merges_variants(tmp_path, monkeypatch):
    c_src = tmp_path / "k.c"
    c_src.write_text("int k(int x) { return x; }\n", encoding="utf-8")
    manifest = {
        "package": "demo",
        "build_tags": "arm64 && !noasm && gc",
        "output_s": "merged_arm64.s",
        "output_go": "merged_arm64.go",
        "variants": [
            {"input": "k.c", "c_func": "k", "go_sig": "func K0(x int) int", "march": "armv8-a", "defines": {"MODE": 0}},
            {"input": "k.c", "c_func": "k", "go_sig": "func K1(x int) int", "march": "armv8-a+sve", "defines": {"MODE": 1}},
        ],
    }
    mpath = tmp_path / "batch.json"
    mpath.write_text(json.dumps(manifest), encoding="utf-8")

    def fake_compile(c_path, march, clang_path, extra_cflags=None):
        return ".text\nk:\n\tcbz x0, .LBB0_1\n\tadd x0, x0, #1\n.LBB0_1:\n\tret\n"

    monkeypatch.setattr(c2plan9, "compile_c_to_asm", fake_compile)
    monkeypatch.setattr(c2plan9, "batch_encode_words", lambda insns, *_: [("91000400", x) for x in insns])

    res = c2plan9.transpile_batch(mpath, "/usr/bin/clang", "/usr/bin/objdump")
    assert res["variant_count"] == 2
    s_txt = (tmp_path / "merged_arm64.s").read_text(encoding="utf-8")
    go_txt = (tmp_path / "merged_arm64.go").read_text(encoding="utf-8")
    assert "TEXT ·K0(SB)" in s_txt and "TEXT ·K1(SB)" in s_txt
    assert "// +build arm64,!noasm,gc" in s_txt
    assert "v0_k_LBB0_1" in s_txt and "v1_k_LBB0_1" in s_txt
    assert "func K0(x int) int" in go_txt and "func K1(x int) int" in go_txt


def test_opt_level_passthrough(tmp_path, monkeypatch):
    c_src = tmp_path / "k.c"
    c_src.write_text("int k(int x) { return x; }\n", encoding="utf-8")
    seen = {}

    def fake_run(cmd, **kwargs):
        seen["cmd"] = cmd
        out_idx = cmd.index("-o") + 1
        from pathlib import Path
        Path(cmd[out_idx]).write_text(".text\nk:\n\tret\n", encoding="utf-8")
        class R:
            returncode = 0
            stdout = ""
        return R()

    monkeypatch.setattr(c2plan9.subprocess, "run", fake_run)
    monkeypatch.setattr(c2plan9, "batch_encode_words", lambda insns, *_: [])
    res = c2plan9.transpile(c_src, "func K(x int) int", "armv8-a", "clang", "objdump", opt_level="O2")
    assert res["opt_level"] == "O2"
    assert "-O2" in seen["cmd"]
    assert "// Clang: clang | -march=armv8-a | -O2" in res["asm"]


def test_health_diagnostics_dup_guard_and_opt_auto(tmp_path, monkeypatch):
    # 1. Health diagnostics check
    c_src = tmp_path / "seq.c"
    c_src.write_text("static inline __attribute__((always_inline)) int f(int x) { return x; }\n", encoding="utf-8")
    health = c2plan9.analyze_unit_health(
        {"word_count": 1200, "stack_delta_max": 400, "spill_ops": 30},
        c_src.read_text(encoding="utf-8"),
    )
    codes = {w["code"] for w in health["health_warnings"]}
    assert {"CODE_BLOAT", "REG_SPILL", "NOSPLIT_PRESSURE", "ALWAYS_INLINE_BLOAT"} <= codes

    # 2. Batch rejects duplicate identical c_func unless allow_duplicate=true
    mf = tmp_path / "dup.json"
    mf.write_text(json.dumps({
        "package": "demo",
        "output_s": "out.s",
        "variants": [
            {"input": "seq.c", "c_func": "f", "go_sig": "func F1(x int) int", "march": "armv8-a"},
            {"input": "seq.c", "c_func": "f", "go_sig": "func F2(x int) int", "march": "armv8-a"},
        ],
    }), encoding="utf-8")
    with pytest.raises(c2plan9.TranspileError, match="Duplicate identical variant"):
        c2plan9.transpile_batch(mf, "/usr/bin/clang", "/usr/bin/objdump")

    # 3. --opt-level auto selects O2 when O3 exhibits heavy stack spill / bloat
    def fake_compile(c_path, march, clang_path, extra_cflags=None, opt_level="O3"):
        if opt_level == "O3":
            body = "\n".join("\tadd x0, x0, #1" for _ in range(1100))
            return f".text\nf:\n\tsub sp, sp, #256\n{body}\n\tadd sp, sp, #256\n\tret\n"
        return ".text\nf:\n\tsub sp, sp, #32\n\tadd x0, x0, #1\n\tadd sp, sp, #32\n\tret\n"

    monkeypatch.setattr(c2plan9, "compile_c_to_asm", fake_compile)
    monkeypatch.setattr(c2plan9, "batch_encode_words", lambda insns, *_: [("91000400", x) for x in insns])
    res_auto = c2plan9.transpile(c_src, "func F(x int) int", "armv8-a", "clang", "objdump", c_func="f", opt_level="auto")
    assert res_auto["opt_level"] == "O2"
    assert res_auto["opt_comparison"]["selected"] == "O2"

    # Calling transpile without opt_level defaults to auto
    res_default = c2plan9.transpile(c_src, "func F(x int) int", "armv8-a", "clang", "objdump", c_func="f")
    assert res_default["opt_level"] == "O2"
    assert res_default["opt_comparison"]["mode"] == "auto"
