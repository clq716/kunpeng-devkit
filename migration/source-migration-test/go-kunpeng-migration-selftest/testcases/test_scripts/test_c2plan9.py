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


def _real_toolchains():
    import shutil
    from pathlib import Path

    clang = shutil.which("clang") or "/usr/bin/clang"
    objdump = shutil.which("llvm-objdump") or shutil.which("objdump") or "/usr/bin/objdump"
    go_bin = shutil.which("go") or "/usr/local/go/bin/go"
    if not Path(clang).is_file() or not Path(go_bin).is_file():
        return None
    return clang, objdump, go_bin


def test_c_proto_validation_accepts_matching_and_half_precision(tmp_path):
    tc = _real_toolchains()
    if tc is None:
        pytest.skip("clang or go binary not available")
    clang, objdump, go_bin = tc

    c_src = tmp_path / "proto_ok.c"
    c_src.write_text(
        """
#include <stdint.h>
#include <stdbool.h>
bool check_buf(const uint8_t *p, int64_t n, uint32_t seed) {
    return (n > 0 && p[0] == (uint8_t)seed);
}
void f16_copy(const _Float16 *src, int64_t slen, __bf16 *dst, int64_t dlen) {
    int64_t n = slen < dlen ? slen : dlen;
    for (int64_t i = 0; i < n; i++) dst[i] = *(__bf16 *)&src[i];
}
_Float16 f16_val(_Float16 a) { return a; }
""",
        encoding="utf-8",
    )
    protos = c2plan9.extract_c_prototypes(c_src, clang, "armv8.2-a+fp16+bf16")
    assert {"check_buf", "f16_copy", "f16_val"} <= set(protos.keys())

    s_ok1 = c2plan9.parse_go_signature("func CheckBuf(p []byte, seed uint32) bool")
    c2plan9.validate_go_c_signature(s_ok1, protos["check_buf"])

    s_ok2 = c2plan9.parse_go_signature("func F16Copy(src []uint16, dst []uint16)")
    c2plan9.validate_go_c_signature(s_ok2, protos["f16_copy"])

    # Scalar _Float16 by value uses FPR (h0), not GPR (R0), so uint16 value param must be rejected.
    s_bad_f16 = c2plan9.parse_go_signature("func F16Val(a uint16) uint16")
    with pytest.raises(c2plan9.TranspileError, match="mismatch"):
        c2plan9.validate_go_c_signature(s_bad_f16, protos["f16_val"])

    res = c2plan9.transpile(
        c_src,
        "func CheckBuf(p []byte, seed uint32) bool",
        "armv8-a",
        clang,
        objdump,
        c_func="check_buf",
        go_bin=go_bin,
    )
    assert res["go_asm_verified"] is True


def test_c_proto_validation_rejects_mismatches(tmp_path):
    tc = _real_toolchains()
    if tc is None:
        pytest.skip("clang or go binary not available")
    clang, objdump, _ = tc

    c_src = tmp_path / "proto_bad.c"
    c_src.write_text(
        "#include <stdint.h>\nint64_t add_i64(const uint8_t *p, int64_t n, int32_t bias) { return n + bias + p[0]; }\n",
        encoding="utf-8",
    )
    # Wrong integer width (int64 vs int32_t)
    with pytest.raises(c2plan9.TranspileError, match="mismatch"):
        c2plan9.transpile(c_src, "func AddI64(p []byte, bias int64) int64", "armv8-a", clang, objdump)
    # Wrong return width (int32 vs int64_t)
    with pytest.raises(c2plan9.TranspileError, match="mismatch"):
        c2plan9.transpile(c_src, "func AddI64(p []byte, bias int32) int32", "armv8-a", clang, objdump)
    # Wrong arity (missing bias)
    with pytest.raises(c2plan9.TranspileError, match="arity mismatch"):
        c2plan9.transpile(c_src, "func AddI64(p []byte) int64", "armv8-a", clang, objdump)


def test_auto_derive_sig_and_export_all_e2e(tmp_path):
    tc = _real_toolchains()
    if tc is None:
        pytest.skip("clang or go binary not available")
    clang, objdump, go_bin = tc

    c_src = tmp_path / "multi.c"
    c_src.write_text(
        """
#include <stdint.h>
static const uint64_t K[2] = {0x9e3779b97f4a7c15ULL, 0xbf58476d1ce4e5b9ULL};
static __attribute__((noinline)) uint64_t mix_helper(uint64_t x, int idx) {
    return (x ^ K[idx & 1]) * 0x94d049bb133111ebULL;
}
uint64_t hash_one(const uint8_t *p, int64_t n) {
    uint64_t h = (uint64_t)n;
    for (int64_t i = 0; i < n; i++) h = mix_helper(h + p[i], (int)i);
    return h;
}
void xor_buf(void *dst, const uint8_t *src, int64_t n) {
    uint8_t *d = (uint8_t *)dst;
    for (int64_t i = 0; i < n; i++) d[i] = src[i] ^ (uint8_t)mix_helper((uint64_t)i, 0);
}
""",
        encoding="utf-8",
    )
    res = c2plan9.transpile_export_all(c_src, "armv8-a", clang, objdump, go_bin=go_bin)
    assert res["exported_count"] == 2
    assert res["go_asm_verified"] is True
    asm = res["asm"]
    assert "TEXT ·HashOne(SB)" in asm
    assert "TEXT ·XorBuf(SB)" in asm
    assert asm.count("TEXT __c2p9_multi_mix_helper<>(SB)") == 1
    assert asm.count("GLOBL __c2p9_multi_ro") == 1
    assert "unsafe.Pointer" in res["go_sigs"][1]

    # Auto-derive single exported function without --go-sig
    single_c = tmp_path / "single.c"
    single_c.write_text("#include <stdint.h>\nint64_t scale_val(int64_t x, int32_t k) { return x * k; }\n", encoding="utf-8")
    res_single = c2plan9.transpile(single_c, None, "armv8-a", clang, objdump, go_bin=go_bin)
    assert res_single["go_sig"] == "func ScaleVal(x int64, k int32) int64"
    assert res_single["go_asm_verified"] is True


def test_elf64_parser_rodata_float_double_align_and_relocs_e2e(tmp_path):
    tc = _real_toolchains()
    if tc is None:
        pytest.skip("clang or go binary not available")
    clang, objdump, go_bin = tc

    c_src = tmp_path / "ro_fp.c"
    c_src.write_text(
        """
#include <stdint.h>
static const double DTBL[4] = {1.5, 2.5, 3.5, 4.5};
static const float  FTBL[4] = {1.25f, 2.25f, 3.25f, 4.25f};
double eval_ro(const uint8_t *p, int64_t n) {
    double acc = 0.0;
    for (int64_t i = 0; i < n; i++) {
        uint8_t idx = p[i] & 3;
        acc += DTBL[idx] + (double)FTBL[idx];
    }
    return acc + DTBL[1] + (double)FTBL[2];
}
""",
        encoding="utf-8",
    )
    o_bytes = c2plan9.compile_c_to_obj(c_src, "armv8-a+simd", clang, opt_level="O2")
    elf_info = c2plan9.parse_elf64_aarch64(o_bytes)
    assert elf_info["rodata_sections"]
    assert "eval_ro" in elf_info["global_funcs"]

    res = c2plan9.transpile(
        c_src,
        "func EvalRo(p []byte) float64",
        "armv8-a+simd",
        clang,
        objdump,
        opt_level="O2",
        go_bin=go_bin,
    )
    assert res["go_asm_verified"] is True
    assert res["rodata_symbols"] >= 1
    assert "DATA __c2p9_EvalRo_ro" in res["asm"]

    # Direct shared-adrp symbol load test: multiple :lo12: loads sharing one adrp base register
    shared_asm = """
\t.section .rodata,"a",@progbits
.LC0:
\t.double 1.5
.LC1:
\t.float 2.25
\t.p2align 3
.LC2:
\t.xword 0x1122334455667788
\t.text
.globl f
f:
\tadrp x9, .LC0
\tldr d0, [x9, :lo12:.LC0]
\tldr s1, [x9, :lo12:.LC1]
\tldr x0, [x9, :lo12:.LC2]
\tret
"""
    unit = c2plan9.lower_clang_assembly(shared_asm, "func F() uint64", "armv8-a", clang, objdump)
    body = "\n".join(unit["text_lines"])
    assert "\tFMOVD __c2p9_F_ro0<>(SB), F0" in body
    assert "\tFMOVS __c2p9_F_ro1<>(SB), F1" in body
    assert "\tMOVD __c2p9_F_ro2<>(SB), R0" in body
    assert "MOVD $__c2p9_F_ro0<>(SB), R9" not in body


def test_elf64_rejects_external_relocation_and_writable_data(tmp_path):
    tc = _real_toolchains()
    if tc is None:
        pytest.skip("clang or go binary not available")
    clang, objdump, _ = tc

    ext_c = tmp_path / "ext_call.c"
    ext_c.write_text("extern int ext_fn(int);\nint f(int x) { return ext_fn(x) + 1; }\n", encoding="utf-8")
    with pytest.raises(c2plan9.TranspileError):
        c2plan9.transpile(ext_c, "func F(x int32) int32", "armv8-a", clang, objdump)

    rw_c = tmp_path / "rw_data.c"
    rw_c.write_text(
        "#include <stdint.h>\nint64_t g_tbl[4] = {1, 2, 3, 4};\nint64_t f(int64_t i) { return g_tbl[i & 3]; }\n",
        encoding="utf-8",
    )
    with pytest.raises(c2plan9.TranspileError, match="non-rodata|External"):
        c2plan9.transpile(rw_c, "func F(i int64) int64", "armv8-a", clang, objdump)


def test_many_args_stack_passing_e2e(tmp_path):
    tc = _real_toolchains()
    if tc is None:
        pytest.skip("clang or go binary not available")
    clang, objdump, go_bin = tc

    c10 = tmp_path / "args10.c"
    c10.write_text(
        """
#include <stdint.h>
int64_t sum10(int64_t a0, int64_t a1, int64_t a2, int64_t a3, int64_t a4,
              int64_t a5, int64_t a6, int64_t a7, int64_t a8, int32_t a9) {
    return a0 + a1 + a2 + a3 + a4 + a5 + a6 + a7 + a8 + (int64_t)a9;
}
""",
        encoding="utf-8",
    )
    res10 = c2plan9.transpile(
        c10,
        "func Sum10(a0, a1, a2, a3, a4, a5, a6, a7, a8 int64, a9 int32) int64",
        "armv8-a",
        clang,
        objdump,
        go_bin=go_bin,
    )
    assert res10["go_asm_verified"] is True
    assert res10["stack_arg_alloc"] == 16
    asm10 = res10["asm"]
    assert asm10.index("MOVD a8+64(FP), R9") < asm10.index("SUB $16, RSP")
    assert asm10.index("MOVW a9+72(FP), R10") < asm10.index("SUB $16, RSP")
    assert asm10.index("SUB $16, RSP") < asm10.index("MOVD R9, 0(RSP)")
    assert asm10.index("ADD $16, RSP") < asm10.index("MOVD R0, ret+80(FP)")

    c15 = tmp_path / "args15.c"
    c15.write_text(
        """
#include <stdint.h>
int64_t sum15(int64_t a0, int64_t a1, int64_t a2, int64_t a3, int64_t a4,
              int64_t a5, int64_t a6, int64_t a7, int64_t a8, int64_t a9,
              int64_t a10, int64_t a11, int64_t a12, int64_t a13, int64_t a14) {
    return a0+a1+a2+a3+a4+a5+a6+a7+a8+a9+a10+a11+a12+a13+a14;
}
""",
        encoding="utf-8",
    )
    res15 = c2plan9.transpile(
        c15,
        "func Sum15(a0, a1, a2, a3, a4, a5, a6, a7, a8, a9, a10, a11, a12, a13, a14 int64) int64",
        "armv8-a",
        clang,
        objdump,
        go_bin=go_bin,
    )
    assert res15["go_asm_verified"] is True
    assert res15["stack_arg_alloc"] == 64

    cmix = tmp_path / "argsmix.c"
    cmix.write_text(
        """
#include <stdint.h>
double sum_mix(int64_t a0, int64_t a1, int64_t a2, int64_t a3, int64_t a4,
               int64_t a5, int64_t a6, int64_t a7, int64_t a8,
               double d0, double d1, double d2, double d3, double d4,
               double d5, double d6, double d7, float f8) {
    return (double)(a0+a1+a2+a3+a4+a5+a6+a7+a8) + d0+d1+d2+d3+d4+d5+d6+d7 + (double)f8;
}
""",
        encoding="utf-8",
    )
    res_mix = c2plan9.transpile(
        cmix,
        "func SumMix(a0, a1, a2, a3, a4, a5, a6, a7, a8 int64, d0, d1, d2, d3, d4, d5, d6, d7 float64, f8 float32) float64",
        "armv8-a",
        clang,
        objdump,
        go_bin=go_bin,
    )
    assert res_mix["go_asm_verified"] is True
    assert res_mix["stack_arg_alloc"] == 16


def test_many_args_rejects_over_7_stack_slots_and_budget_overflow():
    with pytest.raises(c2plan9.TranspileError, match="stack-passed argument slots"):
        c2plan9.parse_go_signature(
            "func TooMany(a0,a1,a2,a3,a4,a5,a6,a7,a8,a9,a10,a11,a12,a13,a14,a15 int64) int64"
        )
    asm = ".text\nf:\n\tsub sp, sp, #512\n\tadd sp, sp, #512\n\tret\n"
    with pytest.raises(c2plan9.TranspileError, match="512B"):
        c2plan9.lower_clang_assembly(
            asm,
            "func F(a0,a1,a2,a3,a4,a5,a6,a7,a8 int64) int64",
            "armv8-a",
            "clang",
            "objdump",
        )


def test_local_static_helper_call_e2e(tmp_path):
    tc = _real_toolchains()
    if tc is None:
        pytest.skip("clang or go binary not available")
    clang, objdump, go_bin = tc

    c_src = tmp_path / "local_call.c"
    c_src.write_text(
        """
#include <stdint.h>
static __attribute__((noinline)) int64_t slow_tail(uint8_t *dst, const uint8_t *src, int64_t n) {
    int64_t acc = 0;
    for (int64_t i = 0; i < n; i++) {
        dst[i] = src[i] ^ 0x33;
        acc += dst[i];
    }
    return acc;
}
int64_t fast_or_slow(uint8_t *dst, int64_t dlen, const uint8_t *src, int64_t slen) {
    int64_t n = dlen < slen ? dlen : slen;
    if (n <= 0) return 0;
    if (n == 1) {
        dst[0] = src[0] ^ 0x33;
        return dst[0];
    }
    return slow_tail(dst, src, n) + 1;
}
""",
        encoding="utf-8",
    )
    res = c2plan9.transpile(
        c_src,
        "func FastOrSlow(dst, src []byte) int64",
        "armv8-a",
        clang,
        objdump,
        go_bin=go_bin,
    )
    assert res["go_asm_verified"] is True
    assert "slow_tail" in res["local_helpers"]
    assert "CALL __c2p9_FastOrSlow_slow_tail<>(SB)" in res["asm"]
    assert "TEXT __c2p9_FastOrSlow_slow_tail<>(SB), NOSPLIT|NOFRAME, $0-0" in res["asm"]

    # Explicit --forbid-local-calls disables local BL lowering
    with pytest.raises(c2plan9.TranspileError, match="local calls disabled"):
        c2plan9.transpile(
            c_src,
            "func FastOrSlow(dst, src []byte) int64",
            "armv8-a",
            clang,
            objdump,
            allow_local_calls=False,
        )

    # Recursive local call cycle must be rejected
    rec_asm = """
\t.text
.globl entry
entry:
\tstp fp, lr, [sp, #-16]!
\tbl helper_a
\tldp fp, lr, [sp], #16
\tret
helper_a:
\tstp fp, lr, [sp, #-16]!
\tbl helper_a
\tldp fp, lr, [sp], #16
\tret
"""
    with pytest.raises(c2plan9.TranspileError, match="Recursive"):
        c2plan9.lower_clang_assembly(rec_asm, "func Entry() int", "armv8-a", clang, objdump)

    # Combined caller + helper stack budget > 512B must be rejected
    big_asm = """
\t.text
.globl entry
entry:
\tsub sp, sp, #272
\tstp fp, lr, [sp, #16]
\tbl helper_big
\tldp fp, lr, [sp, #16]
\tadd sp, sp, #272
\tret
helper_big:
\tsub sp, sp, #256
\tadd sp, sp, #256
\tret
"""
    with pytest.raises(c2plan9.TranspileError, match="512B"):
        c2plan9.lower_clang_assembly(big_asm, "func Entry() int", "armv8-a", clang, objdump)


def test_jump_table_trampoline_e2e(tmp_path):
    tc = _real_toolchains()
    if tc is None:
        pytest.skip("clang or go binary not available")
    clang, objdump, go_bin = tc

    c_jt = tmp_path / "jt.c"
    c_jt.write_text(
        """
#include <stdint.h>
int64_t dispatch_jt(int64_t *a, int64_t n, int32_t mode) {
    switch (mode) {
        case 0:  a[0] = n + 1;  return a[1];
        case 1:  a[1] = n * 3;  return a[2] + 1;
        case 2:  a[2] = n ^ 5;  return a[3] + 2;
        case 3:  a[3] = n - 7;  return a[4] + 3;
        case 4:  a[4] = n | 9;  return a[5] + 4;
        case 5:  a[5] = n & 11; return a[6] + 5;
        case 6:  a[6] = n << 2; return a[7] + 6;
        case 7:  a[7] = n >> 1; return a[0] + 7;
        case 8:  a[0] = n + a[2]; return a[1] ^ n;
        case 9:  a[1] = n - a[3]; return a[2] | n;
        case 10: a[2] = n * a[4]; return a[3] & n;
        case 11: a[3] = n ^ a[5]; return a[4] + n;
        default: return -1;
    }
}
""",
        encoding="utf-8",
    )
    res_jt = c2plan9.transpile(
        c_jt,
        "func DispatchJT(a *int64, n int64, mode int32) int64",
        "armv8-a",
        clang,
        objdump,
        opt_level="O2",
        allow_jump_tables=True,
        go_bin=go_bin,
    )
    assert res_jt["go_asm_verified"] is True
    assert "_c2p9_jtbl_0:" in res_jt["asm"]
    assert "\tJMP (" in res_jt["asm"]
    assert ".LJTI" not in res_jt["asm"]

    # Default mode (allow_jump_tables=False) uses -fno-jump-tables and passes without jump tables
    res_nojt = c2plan9.transpile(
        c_jt,
        "func DispatchJT(a *int64, n int64, mode int32) int64",
        "armv8-a",
        clang,
        objdump,
        opt_level="O2",
        go_bin=go_bin,
    )
    assert res_nojt["go_asm_verified"] is True
    assert "_c2p9_jtbl_" not in res_nojt["asm"]

    # Unvalidated arbitrary indirect `br` must still be rejected even with allow_jump_tables=True
    with pytest.raises(c2plan9.TranspileError, match="Indirect branch"):
        c2plan9.lower_clang_assembly(
            ".text\nbad:\n\tbr x8\n\tret\n",
            "func Bad(x int) int",
            "armv8-a",
            clang,
            objdump,
            allow_jump_tables=True,
        )

    # Stress fixture c2plan9_large_state_machine.c with --allow-jump-tables (loop-hoisted .LJTI)
    from pathlib import Path
    repo_root = Path(__file__).resolve().parents[4]
    sm_c = repo_root / "migration" / "source-migration-test" / "go-kunpeng-migration-selftest" / "fixtures" / "c2plan9_large_state_machine.c"
    bb_dir = repo_root / "migration" / "source-migration" / "go-kunpeng-migration" / "assets" / "plan9-arm64" / "building-blocks"
    if sm_c.is_file():
        res_sm = c2plan9.transpile(
            sm_c,
            "func SMExec(ctx *smCtx) int64",
            "armv8-a+simd",
            clang,
            objdump,
            extra_cflags=[f"-I{bb_dir}"],
            allow_jump_tables=True,
            go_bin=go_bin,
        )
        assert res_sm["go_asm_verified"] is True
        assert "_c2p9_jtbl_0:" in res_sm["asm"]


def test_opt_auto_tries_os_on_reg_spill_without_code_bloat(tmp_path, monkeypatch):
    c_src = tmp_path / "spill.c"
    c_src.write_text("#include <stdint.h>\nint64_t f(int64_t x) { return x + 1; }\n", encoding="utf-8")

    # REG_SPILL guidance mentions noinline local helpers
    h = c2plan9.analyze_unit_health({"word_count": 300, "stack_delta_max": 192, "spill_ops": 28}, "")
    spill_w = next(w for w in h["health_warnings"] if w["code"] == "REG_SPILL")
    assert "noinline" in spill_w["detail"]

    # Mock O3 & O2 with REG_SPILL (<= 1000 words, no CODE_BLOAT) and Os dropping under <=128B budget
    def fake_compile(c_path, march, clang_path, extra_cflags=None, opt_level="O3"):
        spills = {"O3": 26, "O2": 24, "Os": 8}[opt_level]
        frame = {"O3": 192, "O2": 160, "Os": 96}[opt_level]
        spill_lines = "\n".join(f"\tstr x0, [sp, #{8 + (i % 8) * 8}]" for i in range(spills))
        body = "\n".join("\tadd x0, x0, #1" for _ in range(90))
        return f".text\nf:\n\tsub sp, sp, #{frame}\n{spill_lines}\n{body}\n\tadd sp, sp, #{frame}\n\tret\n"

    monkeypatch.setattr(c2plan9, "compile_c_to_asm", fake_compile)
    monkeypatch.setattr(c2plan9, "batch_encode_words", lambda insns, *_: [("91000400", x) for x in insns])

    res = c2plan9.transpile(c_src, "func F(x int64) int64", "armv8-a", "clang", "objdump", c_func="f", opt_level="auto")
    assert res["opt_level"] == "Os"
    assert res["opt_comparison"]["selected"] == "Os"
    assert "Os" in res["opt_comparison"]["tried"]
    assert res["opt_comparison"]["tried"]["O2"]["effective_stack"] == 160
    assert res["opt_comparison"]["tried"]["Os"]["effective_stack"] == 96


