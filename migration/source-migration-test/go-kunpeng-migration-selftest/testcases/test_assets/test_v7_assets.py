"""v7.1 asset-layer unit and integration tests (6 asset layers + plan9_tests factory)."""

import json
import sys

from lib import common

SKILL = common.skill_root()
ASSETS = common.skill_assets()
sys.path.insert(0, str(SKILL / "scripts"))


def test_six_asset_layers_and_indexes():
    sk = json.loads((ASSETS / "standard-kernels" / "index.json").read_text(encoding="utf-8"))
    assert len(sk["kernels"]) == 6
    tier_total = sum(len(k["tiers"]) for k in sk["kernels"])
    assert tier_total == 14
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


def test_match_ops_includes_nonoverlap_and_wild16_primitives():
    txt = (ASSETS / "building-blocks" / "match_ops.h").read_text(encoding="utf-8")
    for fn in ("kp_match_len_scalar", "kp_match_len_neon", "kp_match_len_sve",
               "kp_match_copy_exact", "kp_copy_nonoverlap_neon", "kp_copy_nonoverlap_sve",
               "kp_match_copy_wild16"):
        assert fn in txt, f"Missing helper {fn} in match_ops.h"


def test_plan9_tests_loads_five_templates_and_renders_guard_page(tmp_path):
    import plan9_tests

    catalog, templates, asset_sha = plan9_tests.load_assets()
    assert len(catalog["suites"]) == 28
    assert set(templates) == {
        "differential_test.go.tmpl",
        "benchmark_test.go.tmpl",
        "guard_page_test.go.tmpl",
        "writable_states.go.tmpl",
        "writable_calls.go.tmpl",
    }
    assert asset_sha

    doc = {
        "schema_version": 1,
        "function_id": "selftest-u64-sum",
        "regions": [{
            "id": "r0",
            "semantic_facts": {
                "operation": {"value": "sum", "evidence": "synthetic"},
                "element_bits": {"value": 64, "evidence": "synthetic"},
                "access": {"value": "contiguous", "evidence": "synthetic"},
                "dependency": {"value": "associative-reduction", "evidence": "synthetic"},
                "bounds": {"value": "bounded", "evidence": "synthetic"},
                "result": {"value": "sum-mod-2^64", "evidence": "synthetic"},
                "permits_empty": {"value": True, "evidence": "synthetic"},
            },
        }],
    }
    selection = plan9_tests.select(doc, "r0", [], [], None, catalog, asset_sha)
    assert selection["family"] == "u64-sum"

    bindings = {
        "package_dir": "harnesssynth",
        "package": "harnesssynth",
        "test_name": "TestHarnessSynthU64Sum",
        "actual": "sumActual",
        "reference": "sumReference",
        "reference_evidence": "synthetic oracle for selftest render",
    }
    project = tmp_path / "proj"
    (project / "harnesssynth").mkdir(parents=True)
    work = tmp_path / "work"
    work.mkdir()
    manifest = plan9_tests.render(selection, bindings, work, project, catalog, templates, asset_sha)
    assert manifest.get("differential_tests")
    guard_rendered = templates["guard_page_test.go.tmpl"]
    assert "PROT_NONE" in guard_rendered
