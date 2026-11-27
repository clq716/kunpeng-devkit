"""V2 per-host offset derivation — mechanism tests for the skill's
plan9_host_contract.py (probe subcommand) and plan9_recipe_gen.py compose
--binding/leftover-guard.

Per the skill-purity principle these tests live HERE (source-migration-test),
not in the skill: they validate skill MECHANISMS (probe/bindings/guard), not
a migrated product. Stub host modules are constructed at runtime into
pytest tmp dirs (no static fixtures needed — the stub is 4 lines of Go).

The gate reference: skill scripts/plan9_host_contract.py; compose reference:
skill scripts/plan9_recipe_gen.py compose --binding.
"""
import json
import pathlib
import shutil
import subprocess
import sys

import pytest

SKILL = pathlib.Path(__file__).resolve().parents[4] / "source-migration" / "go-kunpeng-migration"
GATE = SKILL / "scripts" / "plan9_host_contract.py"
GEN = SKILL / "scripts" / "plan9_recipe_gen.py"

FIELDS_4F = {"value": 24, "cursor": 32, "bitsRead": 40}
FIELDS_3F = {"value": 24, "bitsRead": 32}
# ordered (name, type) pairs for stub generation — offsets live only in the
# recipe declaration, the stub needs real Go types
TYPES_4F = [("in", "[]byte"), ("value", "uint64"), ("cursor", "int"), ("bitsRead", "uint8")]
TYPES_3F = [("in", "[]byte"), ("value", "uint64"), ("bitsRead", "uint8")]


def _write_stub(base: pathlib.Path, types):
    """Minimal host module: package zstd with a bitReader of the given
    layout plus the symbols the seqdecode host_contract requires."""
    if base.exists():
        shutil.rmtree(base)
    (base / "zstd").mkdir(parents=True)
    (base / "go.mod").write_text("module example.com/host\n\ngo 1.21\n")
    body = "\n".join(f"\t{name:^8} {typ}" for name, typ in types)
    (base / "zstd" / "bitreader.go").write_text(
        "package zstd\n\ntype bitReader struct {\n" + body + "\n}\n")
    (base / "zstd" / "contract_stubs.go").write_text(
        "package zstd\n\n"
        "type seqVals struct{ ll, ml, mo int }\n\n"
        "const maxCompressedBlockSize = 128 << 10\n\n"
        "var decodeAsmHook func(s *sequenceDecs, seqs []seqVals) error\n\n"
        "type sequenceDecs struct{}\n\n"
        "func (s *sequenceDecs) decodeGo(seqs []seqVals) error { return nil }\n")


def _recipe(tmp_path: pathlib.Path, fields, canonical: str, with_bindings: bool):
    """A test-recipe for the synthetic zstd skeleton: 4-field canonical
    declaration, optionally with layout_bindings for probe mode."""
    (tmp_path / "skeleton.s.tmpl").write_text(
        "package zstd\n\n#include \"textflag.h\"\n\n"
        "TEXT ·{{SYMBOL}}(SB), NOSPLIT, $24-16\n"
        "\tMOVBU {{BR_BITS_READ_OFF}}(R1), R10\n"
        "\tMOVD  {{BR_CURSOR_OFF}}(R1), R12\n"
        "\tMOVBU R10, {{BR_BITS_READ_OFF}}(R1)\n"
        "\tMOVD  R12, {{BR_CURSOR_OFF}}(R1)\n"
        "\tRET\n")
    contract = {
        "canonical": canonical,
        "required_symbols": ["decodeAsmHook", "decodeGo", "seqVals", "maxCompressedBlockSize"],
        "structs": {"bitReader": {"package": "zstd", "type": "bitReader", "fields": dict(fields)}},
    }
    if with_bindings:
        contract["layout_bindings"] = {
            "BR_CURSOR_OFF": {"struct": "bitReader", "field": "cursor"},
            "BR_BITS_READ_OFF": {"struct": "bitReader", "field": "bitsRead"},
        }
    r = {
        "id": "hc-probe-test",
        "package": "zstd",
        "variants_spec": [{
            "name": "sd1", "symbol": "sequenceDecsDecodeArm64", "frame": 24, "level": 1,
            "br_cursor_off": fields["cursor"], "br_bits_read_off": fields["bitsRead"],
        }],
        "skeleton_files": {"asm": "skeleton.s.tmpl"},
        "host_contract": contract,
    }
    p = tmp_path / "recipe.json"
    p.write_text(json.dumps(r))
    return p


def _run(*argv):
    return subprocess.run([sys.executable, *[str(a) for a in argv]], capture_output=True, text=True)


@pytest.mark.parametrize("layout,expect", [
    (FIELDS_4F, dict(BR_CURSOR_OFF=32, BR_BITS_READ_OFF=40)),
    (FIELDS_3F, dict(BR_CURSOR_OFF=None, BR_BITS_READ_OFF=32)),  # cursor missing on 3-field hosts
])
def test_probe_bindings(tmp_path, layout, expect):
    """probe mode emits KEY=VALUE for existing fields and hard-fails on
    fields the host does not have (per-host derivation cannot proceed)."""
    root = tmp_path / "host"
    _write_stub(root, TYPES_4F if layout is FIELDS_4F else TYPES_3F)
    recipe = _recipe(tmp_path, FIELDS_4F, "upstream v1.18.0", with_bindings=True)
    r = _run(GATE, "probe", "--recipe", str(recipe), "--project-root", str(root))
    if expect["BR_CURSOR_OFF"] is not None:
        assert r.returncode == 0, r.stdout + r.stderr
        assert f"BR_CURSOR_OFF={expect['BR_CURSOR_OFF']}" in r.stdout
        assert f"BR_BITS_READ_OFF={expect['BR_BITS_READ_OFF']}" in r.stdout
    else:
        assert r.returncode == 1, r.stdout + r.stderr
        assert "bitReader has no single field cursor" in r.stdout + r.stderr
        assert "per-host 派生无法进行" in r.stdout


def test_verify_matches_host_layout(tmp_path):
    """verify mode: canonical declaration passes on the 4-field host; the
    same declaration on the 3-field host fails with the missing-field error."""
    for layout, want_pass in ((FIELDS_4F, True), (FIELDS_3F, False)):
        root = tmp_path / ("host_" + str(len(layout)))
        _write_stub(root, TYPES_4F if layout is FIELDS_4F else TYPES_3F)
        recipe = _recipe(tmp_path, FIELDS_4F, "upstream v1.18.0", with_bindings=False)
        r = _run(GATE, "--recipe", str(recipe), "--project-root", str(root))
        assert (r.returncode == 0) == want_pass
        if want_pass:
            assert "HOST_CONTRACT_OK" in r.stdout
        else:
            assert "bitReader has no single field cursor" in r.stdout + r.stderr


def test_compose_binding_renders_probed_offsets(tmp_path):
    """compose --binding with probe-emitted values renders the kernel with
    the host's real offsets; without --binding the canonical defaults render
    byte-identically."""
    root = tmp_path / "host"
    _write_stub(root, TYPES_4F)
    recipe = _recipe(tmp_path, FIELDS_4F, "upstream v1.18.0", with_bindings=True)
    pr = _run(GATE, "probe", "--recipe", str(recipe), "--project-root", str(root))
    assert pr.returncode == 0
    bindings = [ln.strip() for ln in pr.stdout.splitlines() if "=" in ln and not ln.startswith(("GATE", "PROBE", "HOST"))]

    out_bound = tmp_path / "out_bound"
    cb = _run(GEN, "compose", "--recipe", str(recipe),
              "--output", str(out_bound), "--package", "zstd", *sum((["--binding", b] for b in bindings), []))
    assert cb.returncode == 0, cb.stderr
    rendered = (out_bound / "sd1_arm64.s").read_text()
    assert f"MOVBU {expect_offsets(bindings, 'BR_BITS_READ_OFF')}(R1)" in rendered
    assert f"MOVD  {expect_offsets(bindings, 'BR_CURSOR_OFF')}(R1), R12" in rendered

    out_default = tmp_path / "out_default"
    cd = _run(GEN, "compose", "--recipe", str(recipe),
              "--output", str(out_default), "--package", "zstd")
    assert cd.returncode == 0
    assert (out_bound / "sd1_arm64.s").read_text() == (out_default / "sd1_arm64.s").read_text()


def expect_offsets(bindings, key):
    for b in bindings:
        if b.startswith(key + "="):
            return b.split("=", 1)[1]
    pytest.fail(f"{key} missing in probe output")


def test_compose_leftover_guard(tmp_path):
    """An unbound {{PLACEHOLDER}} (no spec default, no --binding) must fail
    compose loudly instead of silently landing in the emitted assembly."""
    recipe = tmp_path / "recipe.json"
    (tmp_path / "skeleton.s.tmpl").write_text(
        "package x\n\n#include \"textflag.h\"\n\n"
        "TEXT ·{{SYMBOL}}(SB),0,0\n\tMOVD {{NEEDS_VALUE}}(R1), R0\n\tRET\n")
    recipe.write_text(json.dumps({
        "id": "guard-test", "package": "x",
        "variants_spec": [{"name": "g1", "symbol": "GuardSym", "frame": 0, "level": 1}],
        "skeleton_files": {"asm": "skeleton.s.tmpl"},
    }))
    out = tmp_path / "out"
    r = _run(GEN, "compose", "--recipe", str(recipe), "--output", str(out), "--package", "x")
    assert r.returncode == 2, r.stdout + r.stderr
    assert "{{NEEDS_VALUE}}" in (r.stdout + r.stderr)
    assert not (out / "g1_arm64.s").exists()
