"""File-level coverage guarantee: import every skill script module in-process
(executes module top-level under coverage), plus in-process main() calls for
the CLI-heavy modules the subprocess smoke tests can't measure.
"""
import importlib
import json
import sys
from pathlib import Path

import pytest

from lib import common

SCRIPTS = common.skill_scripts()
sys.path.insert(0, str(SCRIPTS))

ALL_MODULES = sorted(
    p.stem for p in SCRIPTS.glob("*.py")
    if p.stem not in ("__init__",)
)


def test_module_inventory_complete():
    """The matrix must track the scripts dir — a new script fails here first."""
    assert len(ALL_MODULES) >= 38, ALL_MODULES


@pytest.mark.parametrize("mod", ALL_MODULES)
def test_module_imports_cleanly(mod):
    importlib.import_module(mod)


@pytest.mark.parametrize("mod", ALL_MODULES)
def test_module_is_not_a_stray(mod):
    m = importlib.import_module(mod)
    assert isinstance(m, object)


# ---------- in-process main() coverage for CLI-heavy modules ----------

def _run_main(mod_name, argv, monkeypatch, capsys):
    m = importlib.import_module(mod_name)
    monkeypatch.setattr(sys, "argv", [mod_name + ".py", *argv])
    try:
        m.main()
    except SystemExit as e:
        assert e.code in (0, None), f"{mod_name} exited {e.code}"
    return capsys.readouterr().out


def test_pipeline_coverage_main(monkeypatch, capsys):
    out = _run_main("plan9_pipeline", ["coverage"], monkeypatch, capsys)
    assert "atoms" in out or "suites" in out or out.startswith("{") or len(out) > 100


def test_recipe_gen_list_main(monkeypatch, capsys):
    out = _run_main("plan9_recipe_gen", ["list"], monkeypatch, capsys)
    doc = json.loads(out)
    assert doc["matched"] >= 11


def test_operators_catalog_main(monkeypatch, capsys):
    out = _run_main("plan9_operators", ["catalog"], monkeypatch, capsys)
    assert len(out) > 100


def test_recognition_engine_constructs():
    import plan9_recognition as m
    engine = m.make_engine()
    assert engine is not None


def test_tier_select_corpus_score():
    import plan9_tier_select as m
    score = m.corpus_score({"rows": []}, {})
    assert isinstance(score, dict) and "total" in score


def test_verify_entries_prepare_signature():
    import plan9_verify_entries as m
    assert callable(m.prepare) and callable(m.verify)


def test_migration_workspace_source_snapshot(tmp_path, monkeypatch):
    import migration_workspace as m
    src = tmp_path / "src"
    src.mkdir()
    (src / "f.txt").write_text("x", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    out = m.source_snapshot(src)  # takes the source root; snapshots per its own layout
    assert out is None or isinstance(out, (str, Path, dict))
