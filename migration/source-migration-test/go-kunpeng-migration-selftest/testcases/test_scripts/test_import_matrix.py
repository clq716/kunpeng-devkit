"""File-level coverage guarantee: import all 19 non-vendor script modules in go-kunpeng-migration."""

import importlib
import sys

import pytest

from lib import common

SCRIPTS = common.skill_scripts()
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(SCRIPTS / "plan9-cfg"))

ALL_MODULES = sorted(
    p.stem
    for p in list(SCRIPTS.glob("*.py")) + list((SCRIPTS / "plan9-cfg").glob("*.py"))
    if p.stem != "__init__"
)


def test_module_inventory_exact():
    """Inventory must stay lean at 19 modules (redundant v6 scripts deleted)."""
    assert len(ALL_MODULES) == 19, f"Expected 19 scripts, got {len(ALL_MODULES)}: {ALL_MODULES}"


@pytest.mark.parametrize("mod", ALL_MODULES)
def test_module_imports_cleanly(mod):
    m = importlib.import_module(mod)
    assert m is not None
