"""Eval-driven regression suite for go-kunpeng-migration (kept strictly outside skill)."""

import json
import pathlib
import re
import sys

import pytest

from lib import common

SKILL = common.skill_root()
SCRIPTS = common.skill_scripts()
sys.path.insert(0, str(SCRIPTS))

EVAL_DOC = json.loads((pathlib.Path(__file__).resolve().parent / "eval_cases.json").read_text(encoding="utf-8"))


def _parse_frontmatter(path: pathlib.Path):
    lines = path.read_text(encoding="utf-8").splitlines()
    assert lines and lines[0].strip() == "---", f"Missing YAML frontmatter in {path}"
    fm = {}
    for ln in lines[1:]:
        if ln.strip() == "---":
            break
        if ":" in ln and not ln.startswith(" "):
            k, v = ln.split(":", 1)
            fm[k.strip()] = v.strip()
    return fm


def test_all_skill_frontmatter_trigger_boundaries():
    skill_mds = sorted(SKILL.rglob("SKILL.md"))
    assert len(skill_mds) == 6
    for md in skill_mds:
        fm = _parse_frontmatter(md)
        desc = fm.get("description", "")
        assert fm.get("name"), f"Empty name in {md}"
        assert desc, f"Empty description in {md}"
        assert len(desc) <= 180, f"L1 description too long ({len(desc)} chars) in {md.relative_to(SKILL)}"
        assert any(kw in desc for kw in ("不适用", "不触发", "排除")), (
            f"Missing negative trigger boundary in {md.relative_to(SKILL)}: {desc}"
        )


def test_progressive_disclosure_and_doc_hygiene():
    md_files = sorted(
        p for p in SKILL.rglob("*.md")
        if not any(part in p.parts for part in ("vendor", "__pycache__", ".ruff_cache", ".git"))
    )
    texts = {str(p.relative_to(SKILL)): p.read_text(encoding="utf-8") for p in md_files}

    # 1. Zero broken relative links & zero orphan docs
    broken = []
    for doc in md_files:
        txt = texts[str(doc.relative_to(SKILL))]
        for m in re.finditer(r"\[[^\]]+\]\(([^)#\s]+)(?:#[^)\s]*)?\)", txt):
            target = m.group(1)
            if target.startswith(("http://", "https://", "mailto:")):
                continue
            if not (doc.parent / target).resolve().exists():
                broken.append(f"{doc.relative_to(SKILL)} -> {target}")
    assert not broken, f"Broken relative links: {broken}"

    orphans = [
        rel for rel in sorted(texts)
        if rel != "SKILL.md"
        and not rel.startswith("assets/plan9-arm64/playbooks/")
        and not any(o != rel and (pathlib.Path(rel).name in t or rel in t) for o, t in texts.items())
    ]
    assert not orphans, f"Orphan markdown docs: {orphans}"

    # 2. Zero stale 6-stage / old log / pure-go conflict / AI buzzwords / prose em-dashes / oversized paragraphs
    stale_rx = re.compile(
        r"六阶段|阶段\s*6|Phase\s*6|fix_history\.txt|source_changes\.txt|"
        r"stage_2_pending_items\.md|bodies\.py|zstd-fse|"
        r"回滚纯\s*Go|保持纯\s*Go|纯\s*Go\s*替代|纯\s*Go\s*已最快|纯\s*Go\s*基线或回退|"
        r"env_provision\.sh|go1\.27\.3|has_real_arm64_codegen\s*==\s*true|"
        r"gcc\s*\+\s*objdump|gcc\s+-march|共享参考|仅在\s*profile\s*确认|"
        r"仅无纯\s*Go\s*回退且必需时保留汇编|紧急调试需加\s*--allow-partial"
    )
    buzz_rx = re.compile(
        r"闭环|硬闸门|重门禁|定轨|建账|销账|打通|止损|挤爆|暴跌|健康体检|健康诊断|"
        r"开放世界|底座|蓝图|发力点|避坑|利器|正交分层|彻底免疫|天然免疫|绿基线|画像"
    )
    em_rx = re.compile(r"——| — ")

    for rel, txt in texts.items():
        assert not stale_rx.search(txt), f"Stale/conflicting term found in {rel}"
        assert not buzz_rx.search(txt), f"AI buzzword found in {rel}"

        in_code = False
        in_fm = False
        for i, ln in enumerate(txt.splitlines(), 1):
            if i == 1 and ln.strip() == "---":
                in_fm = True
                continue
            if in_fm:
                if ln.strip() == "---":
                    in_fm = False
                continue
            if ln.strip().startswith("```"):
                in_code = not in_code
                continue
            if in_code or ln.strip().startswith("|"):
                continue
            assert not em_rx.search(ln), f"Prose em-dash found at {rel}:{i}"
            assert len(ln) < 200, f"Oversized paragraph ({len(ln)} chars) at {rel}:{i}"


@pytest.mark.parametrize("case", EVAL_DOC["cases"], ids=lambda c: c["id"])
def test_eval_cases_preflight_routing(tmp_path, case):
    import preflight_scan

    for rel_path, content in case["files"].items():
        fp = tmp_path / rel_path
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(content, encoding="utf-8")

    res = preflight_scan.scan_project(tmp_path)
    exp = case["expect"]
    assert res["routing"]["recommended_track"] == exp["recommended_track"]
    assert res["routing"]["arm64_asm_policy"] == exp["arm64_asm_policy"]
    assert res["routing"]["devkit_required"] is exp["devkit_required"]

    blockers = set(res["routing"].get("confirmation_blockers") or [])
    for req_b in exp["must_include_blockers"]:
        assert req_b in blockers, f"Expected blocker {req_b} missing for {case['id']}: {blockers}"
    for exc_b in exp["must_exclude_blockers"]:
        assert exc_b not in blockers, f"Unexpected blocker {exc_b} present for {case['id']}: {blockers}"


def test_gate_blocks_unguarded_cgo_x86_and_allows_guarded(tmp_path):
    import state_manager

    bad_proj = tmp_path / "bad_cgo"
    bad_proj.mkdir()
    (bad_proj / "vec.go").write_text(
        'package vec\n/*\n#include <immintrin.h>\nvoid add() { __m256 a; }\n*/\nimport "C"\n',
        encoding="utf-8",
    )
    hits = state_manager._check_unguarded_cgo_x86(bad_proj)
    assert len(hits) >= 2 and any("vec.go:3" in h for h in hits)

    good_proj = tmp_path / "good_cgo"
    good_proj.mkdir()
    (good_proj / "vec.go").write_text(
        'package vec\n/*\n#if defined(__x86_64__)\n#include <immintrin.h>\nvoid add() { __m256 a; }\n#elif defined(__aarch64__)\n#include <arm_neon.h>\n#endif\n*/\nimport "C"\n',
        encoding="utf-8",
    )
    assert state_manager._check_unguarded_cgo_x86(good_proj) == []

    amd64_only_proj = tmp_path / "amd64_only_cgo"
    amd64_only_proj.mkdir()
    (amd64_only_proj / "vec_amd64.go").write_text(
        'package vec\n/*\n#include <immintrin.h>\n*/\nimport "C"\n',
        encoding="utf-8",
    )
    assert state_manager._check_unguarded_cgo_x86(amd64_only_proj) == []


def test_exception_handling_doc_and_good_bad_cases_present():
    eh = SKILL / "references" / "exception-handling.md"
    assert eh.is_file()
    eh_txt = eh.read_text(encoding="utf-8")
    assert "no_go_sources" in eh_txt and "render-bench" in eh_txt and "wt-merge" in eh_txt
    assert "exception-handling.md" in (SKILL / "SKILL.md").read_text(encoding="utf-8")

    for rel in (
        "source-migration-scan/SKILL.md",
        "references/plan9-operator-workflow.md",
        "source-migration-scan/references/plan9/arm64-performance-patterns.md",
    ):
        txt = (SKILL / rel).read_text(encoding="utf-8")
        assert "正例（Good）" in txt and "反例（Bad）" in txt, f"Missing Good/Bad case in {rel}"


def test_referenced_skill_scripts_all_exist():
    existing = {
        p.relative_to(SCRIPTS).as_posix()
        for p in SCRIPTS.rglob("*")
        if p.is_file() and "vendor" not in p.parts
    }
    md_files = sorted(
        p for p in SKILL.rglob("*.md")
        if not any(part in p.parts for part in ("vendor", "__pycache__", ".ruff_cache", ".git"))
    )
    missing = []
    for md in md_files:
        txt = md.read_text(encoding="utf-8")
        for m in re.finditer(r"scripts/([A-Za-z0-9_./-]+\.(?:py|sh))", txt):
            ref = m.group(1)
            if ref not in existing:
                missing.append(f"{md.relative_to(SKILL)} -> scripts/{ref}")
    assert not missing, f"Nonexistent scripts referenced in docs: {missing}"
