"""Unit tests for v7.1 preflight_scan (accel tags & comment-aware avo) and plan9-cfg brief."""

import sys

from lib import common

SCRIPTS = common.skill_scripts()
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(SCRIPTS / "plan9-cfg"))

import brief  # noqa: E402
import preflight_scan  # noqa: E402


def test_preflight_detects_missing_arm64_accel_and_comment_only_avo(tmp_path):
    (tmp_path / "go.mod").write_text("module example.com/test\ngo 1.24\n", encoding="utf-8")
    (tmp_path / "internal" / "le").mkdir(parents=True)
    (tmp_path / "internal" / "le" / "unsafe_enabled.go").write_text(
        "//go:build (amd64 || ppc64le || riscv64) && !nounsafe && !purego\npackage le\n",
        encoding="utf-8",
    )
    (tmp_path / "internal" / "le" / "unsafe_ok.go").write_text(
        "//go:build (amd64 || arm64 || ppc64le) && !nounsafe\npackage le\n",
        encoding="utf-8",
    )
    (tmp_path / "zstd" / "_generate").mkdir(parents=True)
    (tmp_path / "zstd" / "_generate" / "gen.go").write_text(
        'package main\nimport _ "github.com/mmcloughlin/avo/build"\n'
        '// On arm64, TZCNT lowers cleanly\n/* also mentions arm64 */\nfunc main() {}\n',
        encoding="utf-8",
    )
    (tmp_path / "zstd" / "seq_amd64.s").write_text("TEXT ·seq(SB), $0-8\n\tPXOR X0, X0\n\tRET\n", encoding="utf-8")

    res = preflight_scan.scan_project(tmp_path)
    accel_paths = [x["path"] for x in res["build_tags"]["missing_arm64_accel_files"]]
    assert accel_paths == ["internal/le/unsafe_enabled.go"]
    assert "nounsafe" in res["build_tags"]["detected_negative_tags"]
    assert "purego" in res["build_tags"]["detected_negative_tags"]
    assert res["plan9_asm"]["files"][0]["has_go_fallback"] is False
    assert res["generators"]["avo"][0]["mentions_arm64"] is True
    assert res["generators"]["avo"][0]["has_real_arm64_codegen"] is False
    # Should route perf-kernel instead of misrouting to generator
    assert res["routing"]["recommended_track"] == "perf-kernel"


def test_preflight_detects_real_arm64_avo_codegen(tmp_path):
    (tmp_path / "go.mod").write_text("module example.com/realavo\ngo 1.24\n", encoding="utf-8")
    (tmp_path / "pkg" / "_generate").mkdir(parents=True)
    (tmp_path / "pkg" / "_generate" / "gen.go").write_text(
        'package main\nimport _ "github.com/mmcloughlin/avo/build"\n'
        'func main() { ConstraintExpr("arm64 && !noasm") }\n',
        encoding="utf-8",
    )
    (tmp_path / "pkg" / "k_amd64.s").write_text("TEXT ·k(SB), $0-8\n\tRET\n", encoding="utf-8")
    res = preflight_scan.scan_project(tmp_path)
    assert res["generators"]["avo"][0]["has_real_arm64_codegen"] is True
    assert res["routing"]["recommended_track"] == "generator"


def test_brief_groups_bmi2_and_detects_magic_and_gc_writes():
    fake_cpg = {
        "go_hosts": [
            {
                "name": "decodeSync",
                "package": "zstd",
                "file": "zstd/seqdec_asm.go",
                "signature": "func sequenceDecs_decodeSync_amd64(s *seqDec)",
                "gc_pointer_slots": [],
                "assembly": ["fn_amd64", "fn_bmi2"],
            }
        ],
        "functions": [
            {
                "id": "fn_amd64",
                "goarch": "amd64",
                "name": "·sequenceDecs_decodeSync_amd64",
                "file": "zstd/seqdec_amd64.s",
                "line": 100,
                "regions": [{"kind": "loop", "blocks": ["b0"]}],
                "edges": [],
                "blocks": [{
                    "id": "b0",
                    "reachable": True,
                    "live_in": [],
                    "instructions": [{"op": "MOVOU", "args": ["(SI)", "X0"], "operands": [{"value": 0x82F63B78}], "memory": [{"access": "read"}], "flow": ""}],
                }],
            },
            {
                "id": "fn_bmi2",
                "goarch": "amd64",
                "name": "·sequenceDecs_decodeSync_bmi2",
                "file": "zstd/seqdec_amd64.s",
                "line": 400,
                "regions": [],
                "edges": [],
                "blocks": [{
                    "id": "b0",
                    "reachable": True,
                    "live_in": [],
                    "instructions": [{"op": "SHRXQ", "args": ["CX", "AX", "BX"], "operands": [], "memory": [], "flow": "", "gc_pointer_writes": ["ctx.ptr"]}],
                }],
            },
        ],
    }
    doc = brief.build_briefs(fake_cpg, None)
    assert doc["function_count"] == 2
    b0, b1 = doc["briefs"]
    assert b0["variant_role"] == "primary"
    assert b1["variant_role"] == "redundant-x86-tier"
    assert any("CRC32C" in m["meaning"] for m in b0["fingerprints"]["magic_constants"])
    assert any("gc-pointer-writes" in r for r in b1["suggested_routes"])
    assert b1["c2plan9_recommended"] is False or isinstance(b1["c2plan9_recommended"], bool)
    assert b0["fast_path"] is True
    assert b0["recommended_tiers"] == ["hw_crc32"]


def test_brief_locks_xxhash64_to_scalar_fast_path():
    fake_cpg = {
        "go_hosts": [{
            "name": "writeBlocks",
            "package": "xxhash",
            "file": "xxhash/xxhash_asm.go",
            "signature": "func writeBlocks(d *[4]uint64, b []byte) int",
            "gc_pointer_slots": [],
            "assembly": ["fn_xxh"],
        }],
        "functions": [{
            "id": "fn_xxh",
            "goarch": "amd64",
            "name": "·writeBlocks",
            "file": "xxhash/xxhash_amd64.s",
            "line": 10,
            "regions": [{"kind": "loop", "blocks": ["b0"]}],
            "edges": [],
            "blocks": [{
                "id": "b0",
                "reachable": True,
                "live_in": [],
                "instructions": [
                    {"op": "IMULQ", "args": ["AX", "BX"], "operands": [{"value": 0x9E3779B185EBCA87}], "memory": [{"access": "read"}], "flow": ""}
                    for _ in range(30)
                ],
            }],
        }],
    }
    doc = brief.build_briefs(fake_cpg, None)
    b = doc["briefs"][0]
    assert b["matched_standard_kernel"] == "standard-kernel:xxhash64"
    assert b["fast_path"] is True
    assert b["recommended_tiers"] == ["scalar"]
    assert "xxhash64/scalar.c" in b["standard_kernel_sources"]["scalar"]["src"]


def test_prepare_uses_mtime_cache(tmp_path):
    import prepare

    proj = tmp_path / "proj"
    proj.mkdir()
    work = tmp_path / "work"
    bin_path = work / "build" / "plan9-cfg" / "plan9-cfg"
    bin_path.parent.mkdir(parents=True)
    bin_path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    bin_path.chmod(0o755)
    res = prepare.prepare(proj, work, build_go=None, force=False)
    assert res["status"] == "available" and res["cached"] is True


def test_preflight_excludes_negated_amd64_fallback_from_accel_tags(tmp_path):
    import preflight_scan

    assert (
        preflight_scan.is_missing_arm64_accel_file(
            "pkg/fallback.go",
            "package pkg\n",
            ["!amd64 || noasm || nounsafe"],
        )
        is False
    )
    assert (
        preflight_scan.is_missing_arm64_accel_file(
            "pkg/accel.go",
            "package pkg\n",
            ["(amd64 || ppc64le) && !nounsafe"],
        )
        is True
    )


def test_preflight_classifies_hw_probe_benchmarks_and_sibling_compat_go(tmp_path, monkeypatch):
    (tmp_path / "go.mod").write_text("module example.com/cls\ngo 1.16\n", encoding="utf-8")
    (tmp_path / "cpuinfo").mkdir()
    (tmp_path / "cpuinfo" / "cpuinfo_amd64.s").write_text(
        "//go:build amd64\nTEXT ·cpuid(SB), $0-24\n\tCPUID\n\tXGETBV\n\tRET\n",
        encoding="utf-8",
    )
    (tmp_path / "cpuinfo" / "cpuinfo_other.go").write_text("//go:build !amd64\npackage cpuinfo\n", encoding="utf-8")
    (tmp_path / "codec").mkdir()
    (tmp_path / "codec" / "decode_amd64.s").write_text(
        "TEXT ·dec(SB), $0-8\nloop:\n\tPXOR X0, X0\n\tJNZ loop\n\tRET\n",
        encoding="utf-8",
    )
    (tmp_path / "codec" / "decode_generic.go").write_text("//go:build !amd64 || noasm\npackage codec\n", encoding="utf-8")
    (tmp_path / "codec" / "decode_test.go").write_text("package codec\nfunc BenchmarkDecode(b *testing.B) {}\n", encoding="utf-8")

    proj = preflight_scan.scan_project(tmp_path)
    by_path = {f["path"]: f for f in proj["plan9_asm"]["files"]}
    assert by_path["cpuinfo/cpuinfo_amd64.s"]["kernel_kind"] == "hw-probe"
    assert by_path["codec/decode_amd64.s"]["kernel_kind"] == "compute-kernel"
    assert by_path["codec/decode_amd64.s"]["pkg_benchmarks"] == ["BenchmarkDecode"]
    assert "decode_generic.go" in by_path["codec/decode_amd64.s"]["go_fallback_files"]

    # Generic sibling toolchain discovery
    tc = tmp_path / "toolchains"
    go_new = tc / "go" / "bin" / "go"
    go_old = tc / "go1.16.15" / "bin" / "go"
    for g in (go_new, go_old):
        g.parent.mkdir(parents=True)
        g.write_text("#!/bin/sh\n", encoding="utf-8")
        g.chmod(0o755)
    monkeypatch.setattr(preflight_scan.shutil, "which", lambda name: str(go_new) if name == "go" else None)
    monkeypatch.setattr(
        preflight_scan,
        "run_cmd",
        lambda argv, timeout=10: (0, "go version go1.26.1 linux/arm64") if "go1.16" not in argv[0] else (0, "go version go1.16.15 linux/arm64"),
    )
    host = preflight_scan.probe_host(tmp_path / "missing_manifest.json", tmp_path)
    assert host["tools"]["compat_go"] == str(go_old)


def test_brief_routes_xxhash_sum64_and_lists_distinct_families():
    fake_cpg = {
        "go_hosts": [{
            "name": "Sum64",
            "package": "xxhash",
            "file": "xxhash/sum64_asm.go",
            "signature": "func Sum64(b []byte) uint64",
            "gc_pointer_slots": [],
            "assembly": ["fn_sum", "fn_sum_bmi2"],
        }],
        "functions": [
            {
                "id": "fn_sum",
                "goarch": "amd64",
                "name": "·Sum64_amd64",
                "file": "xxhash/xxhash_amd64.s",
                "line": 10,
                "regions": [{"kind": "loop", "blocks": ["b0"]}],
                "edges": [],
                "blocks": [{
                    "id": "b0",
                    "reachable": True,
                    "live_in": [],
                    "instructions": [{"op": "IMULQ", "args": ["AX", "BX"], "operands": [{"value": 0x9E3779B185EBCA87}], "memory": [{"access": "read"}], "flow": ""}],
                }],
            },
            {
                "id": "fn_sum_bmi2",
                "goarch": "amd64",
                "name": "·Sum64_bmi2",
                "file": "xxhash/xxhash_amd64.s",
                "line": 60,
                "regions": [],
                "edges": [],
                "blocks": [{"id": "b0", "reachable": True, "live_in": [], "instructions": []}],
            },
        ],
    }
    doc = brief.build_briefs(fake_cpg, None)
    assert doc["distinct_primary_families"] == ["Sum64"]
    b0 = doc["briefs"][0]
    assert b0["matched_standard_kernel"] == "standard-kernel:xxhash64-sum64"
    assert "xxhash64/sum64_scalar.c" in b0["standard_kernel_sources"]["scalar"]["src"]
    assert "Distinct Primary Families (1)" in brief.render_markdown(doc)


def test_preflight_mandatory_arm64_policy_and_auto_confirm(tmp_path):
    # Even a small <120L scalar amd64 .s must force perf-kernel + zero user confirm when tools exist
    p_small = tmp_path / "small_scalar"
    (p_small / "mathpkg").mkdir(parents=True)
    (p_small / "go.mod").write_text("module example.com/smallscalar\ngo 1.24\n", encoding="utf-8")
    (p_small / "mathpkg" / "sum_amd64.s").write_text("TEXT ·sum(SB), $0-8\n\tADDQ $1, AX\n\tRET\n", encoding="utf-8")
    (p_small / "mathpkg" / "sum_other.go").write_text("//go:build !amd64 || noasm\npackage mathpkg\n", encoding="utf-8")

    ready_host = {"tools": {"go_installations": [{"path": "/usr/bin/go"}], "clang": {"path": "/usr/bin/clang"}}}
    r_ready = preflight_scan.scan_project(p_small, host=ready_host)["routing"]
    assert r_ready["recommended_track"] == "perf-kernel"
    assert r_ready["has_actionable_amd64_asm"] is True
    assert r_ready["actionable_amd64_asm_count"] == 1
    assert r_ready["arm64_asm_policy"] == "mandatory-no-go-fallback"
    assert r_ready["requires_user_confirmation"] is False
    assert r_ready["confirmation_blockers"] == []

    no_clang_host = {"tools": {"go_installations": [{"path": "/usr/bin/go"}], "clang": None}}
    r_miss = preflight_scan.scan_project(p_small, host=no_clang_host)["routing"]
    assert r_miss["requires_user_confirmation"] is True
    assert "missing_clang" in r_miss["confirmation_blockers"]

    # hw-probe-only or pure-Go repo routes to lightweight with no actionable asm
    p_hw = tmp_path / "hw_only"
    (p_hw / "cpuinfo").mkdir(parents=True)
    (p_hw / "go.mod").write_text("module example.com/hwonly\ngo 1.24\n", encoding="utf-8")
    (p_hw / "cpuinfo" / "cpuid_amd64.s").write_text("TEXT ·cpuid(SB), $0-8\n\tCPUID\n\tRET\n", encoding="utf-8")
    (p_hw / "cpuinfo" / "cpuid_other.go").write_text("//go:build !amd64\npackage cpuinfo\n", encoding="utf-8")
    r_hw = preflight_scan.scan_project(p_hw, host=ready_host)["routing"]
    assert r_hw["recommended_track"] == "lightweight"
    assert r_hw["has_actionable_amd64_asm"] is False
    assert r_hw["arm64_asm_policy"] == "none"
    assert r_hw["requires_user_confirmation"] is False
