"""v7.1 asset-layer unit and integration tests (6 asset layers + plan9_tests factory)."""

import json
import sys

from lib import common

SKILL = common.skill_root()
ASSETS = common.skill_assets()
sys.path.insert(0, str(SKILL / "scripts"))


def test_six_asset_layers_and_indexes():
    sk = json.loads((ASSETS / "standard-kernels" / "index.json").read_text(encoding="utf-8"))
    assert len(sk["kernels"]) == 7
    tier_total = sum(len(k["tiers"]) for k in sk["kernels"])
    assert tier_total == 15
    for k in sk["kernels"]:
        for _, meta in k["tiers"].items():
            assert (ASSETS / "standard-kernels" / meta["src"]).is_file()

    pb = json.loads((ASSETS / "playbooks" / "index.json").read_text(encoding="utf-8"))
    assert len(pb["playbooks"]) == 4
    for p in pb["playbooks"]:
        assert (ASSETS / "playbooks" / p["file"]).is_file()
        for bb in p.get("building_blocks") or []:
            assert (ASSETS / "building-blocks" / bb).is_file()

    cdoc = json.loads((ASSETS / "contracts" / "contracts.json").read_text(encoding="utf-8"))
    contracts = cdoc.get("contracts", cdoc) if isinstance(cdoc, dict) else cdoc
    assert len(contracts) == 40


def test_match_ops_and_bitbuf_primitives():
    txt = (ASSETS / "building-blocks" / "match_ops.h").read_text(encoding="utf-8")
    for fn in ("kp_match_len_scalar", "kp_match_len_neon", "kp_match_len_sve",
               "kp_match_copy_exact", "kp_copy_nonoverlap_neon", "kp_copy_nonoverlap_sve",
               "kp_match_copy_wild16", "kp_copy16_fast"):
        assert fn in txt, f"Missing helper {fn} in match_ops.h"
    btxt = (ASSETS / "building-blocks" / "bitbuf_ops.h").read_text(encoding="utf-8")
    for fn in ("kp_bitbuf_refill_lsb64", "kp_bitbuf_append_lsb64",
               "kp_bitbuf_refill_tail32", "kp_bitbuf_refill_tail64", "kp_bitbuf_extract_msb"):
        assert fn in btxt, f"Missing helper {fn} in bitbuf_ops.h"


def test_five_test_templates_and_guard_page_render(tmp_path):
    import go_verify_gate

    tests_dir = ASSETS / "tests"
    catalog = json.loads((tests_dir / "cases.json").read_text(encoding="utf-8"))
    assert catalog.get("schema_version") == 1
    assert len(catalog["suites"]) == 28

    expected_tmpls = {
        "differential_test.go.tmpl",
        "benchmark_test.go.tmpl",
        "guard_page_test.go.tmpl",
        "writable_states.go.tmpl",
        "writable_calls.go.tmpl",
    }
    for name in expected_tmpls:
        assert (tests_dir / name).is_file(), f"Missing test asset template: {name}"

    out_go = tmp_path / "guard_test.go"
    rendered = go_verify_gate.render_guard_source("harnesssynth", "TestGuardSynth", "_ = SumU64(guarded)")
    out_go.write_text(rendered, encoding="utf-8")
    txt = out_go.read_text(encoding="utf-8")
    assert "package harnesssynth" in txt
    assert "func TestGuardSynth(t *testing.T)" in txt
    assert "PROT_NONE" in txt
    assert "{{" not in txt

    btxt = go_verify_gate.render_bench_source("harnesssynth", "BenchmarkSynthSizes", "prep", [16, 1024])
    assert "package harnesssynth" in btxt
    assert "func BenchmarkSynthSizes(b *testing.B)" in btxt
    assert '"1KB"' in btxt
    assert "{{" not in btxt
