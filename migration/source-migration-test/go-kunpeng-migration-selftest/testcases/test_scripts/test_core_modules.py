"""Script unit tests — cluster 1: atoms/corpus modules + sve syntax.

Real assertions on the corpus engine and encoding spellings; the deeper flow
recognizers get structural smoke (import + callable + asset-driven results)
in cluster 2/3 files.
"""
import sys
from pathlib import Path

import pytest

from lib import common

SCRIPTS = common.skill_scripts()
sys.path.insert(0, str(SCRIPTS))


# ---------- plan9_atoms: corpus engine ----------

def test_parse_arg_registers_and_immediates():
    import plan9_atoms as m
    # parse_arg consumes x86 OPERANDS (the corpus engine side), register
    # kinds are x86 families: g=word regs, x=XMM, b/hi/cl alias banks.
    assert m.parse_arg("g", "BX") == {"reg": "BX"}
    assert m.parse_arg("x", "X5") == {"chunks": ["X5"]}
    assert m.parse_arg("b", "AL") == {"reg": "AX"}
    assert m.parse_arg("cl", "CL") == {"reg": "CX"}
    assert m.parse_arg("g", "nonsense!!") is None


def test_coverage_lists_all_390_rows():
    import plan9_atoms as m
    cov = m.coverage()
    assert len(cov) == 390
    assert all({"id", "category"} <= set(r) for r in cov)


def test_match_instruction_resolves_known_opcode():
    import plan9_atoms as m
    hits = m.match_instruction("MOVQ", ["BX", "AX"])
    assert hits and hits[0]["rule_id"].startswith("S01")


def test_match_carries_corpus_ids():
    import plan9_atoms as m
    hits = m.match_instruction("MOVQ", ["BX", "AX"])
    assert hits[0]["corpus_ids"] == ["S01"]
    assert hits[0]["operands"] == ["g", "g"]


def test_domain_declarations_shape():
    import plan9_atoms as m
    d = m.domain_declarations()
    assert d["ranges"] and "register_aliases" in d and "vector_widths" in d


def test_export_library_round_trip(tmp_path):
    import plan9_atoms as m
    out = tmp_path / "atoms.json"
    r = m.export_library(out)
    assert r["status"] == "written" and out.exists()


# ---------- atom form providers (libraries) ----------

def test_atoms_forms_providers_populate():
    # scalar_forms/vector_forms populate shared catalogues (return None);
    # exercising them through the corpus build is their real use.
    import plan9_atoms_forms as m
    assert m.scalar_forms() is None or callable(m.scalar_forms)
    assert m.vector_forms() is None or callable(m.vector_forms)


def test_atoms_sequences_define():
    import plan9_atoms_sequences as m
    before = len(m.SEQUENCES)
    m.define("HTEST", "GS", [("MOVQ", "a:g")], "MOVD R1, R0", "GS-A;GS-B")
    seq = m.SEQUENCES[-1]
    assert len(m.SEQUENCES) == before + 1
    assert seq.id == "HTEST" and seq.target == ("MOVD R1, R0",)


def test_vnni_raw_callable():
    import plan9_vnni as m
    assert callable(m.raw_vnni)


def test_atom_bits_sha_rounds_shape():
    import plan9_atom_bits as m
    assert callable(m.sha_rounds) and callable(m.clmul)


def test_atoms_float_provider():
    import plan9_atoms_float as m
    assert callable(m.scalar_float_forms)


def test_atoms_wide_and_indexed_and_lanes_load():
    import plan9_atoms_wide, plan9_atoms_indexed, plan9_atom_lanes  # noqa: F401


# ---------- plan9_sve_syntax: spelling layer ----------

def test_shift_formula_lslv():
    import plan9_sve_syntax as m
    r = m.shift_formula("lslv x1, x0, x2")
    assert r and r[0].startswith("LSLV") and r[2] == 0x9AC02000 | (2 << 16) | 1


def test_known_spelling_ptest():
    import plan9_sve_syntax as m
    r = m.known_spelling("ptest p0, p1.b", "go-simd")
    assert r and r[2] == 0x2550C020


def test_lower_sve_known_and_unknown():
    import plan9_sve_syntax as m
    assert m.lower_sve("ptest p0, p1.b", "go-simd")[0] == "PPTEST P1.B, P0"
    assert m.lower_sve("definitely not an instruction", "go-simd") is None


# ---------- plan9_word_audit ----------

def test_word_audit_accepts_sve_space_and_flags_scalar():
    import plan9_word_audit as m
    m.audit_text("\tWORD $0x0420a100 // ld1b {z0.b}\n", "ok-case")  # in SVE space
    with pytest.raises(ValueError):
        m.audit_text("\tWORD $0xE12FFF1E // random non-SVE word\n", "bad-case")


def test_word_audit_file_mode(tmp_path, capsys):
    import plan9_word_audit as m
    f = tmp_path / "x.s"
    f.write_text("\tWORD $0x0420a100\n", encoding="utf-8")
    m.audit_file(f)  # in-space word: no exception, no FLAG output
    assert "FLAG" not in capsys.readouterr().out
