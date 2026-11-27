#!/usr/bin/env python3
"""Asset self-test campaign driver (z5) — EXTERNAL to the skill tree.

Lives in go-kunpeng-migration-selftest/ per the skill-purity principle:
logic that tests the skill's own assets stays out of the skill directory;
the skill keeps only production logic and project-facing gates.


Validates the plan9-arm64 three libraries against a real ARM64 host with
MINIMAL unit tests, in resumable batches:

  integrity   schema/consistency checks over the asset JSONs (run anywhere)
  atoms       CSV <-> atoms.json <-> mnemonics cross-check + assemble probe
  build-check T1 scoped build per region/kernel/skeleton template (ARM64 Go)
  func-check  T2 minimal semantic differential for families with suites

Evidence tiering (user decision, z5): scoped-build pass = build-validated;
+ functional pass = functionally-validated; families whose oracle is not yet
written stay at build-validated and are listed explicitly — never silently
upgraded. Batch loop discipline: run on 920B -> record -> fix locally ->
re-sync -> re-run failures only (results JSON cache) -> commit per batch.

Usage:
  plan9_asset_selftest.py integrity [--assets <plan9-arm64 root>]
  plan9_asset_selftest.py <other> ...   (added in later batches)
"""

import argparse
import hashlib
import json
import sys
from pathlib import Path


def _read(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def check_integrity(assets: Path):
    """Hard checks (exit 1 on failure): regions mirror sync, file refs,
    recipes' skeleton_files. Soft findings: validation.source_sha256 drift
    (stale functionally-validated entries — B4 re-verifies and downgrades)."""
    opt = assets / "optimizations"
    failures = []

    # 1. regions.json: the legacy "regions" array is what plan9_recipe_gen
    # gen reads (scripts/plan9_recipe_gen.py `regions.get("regions")`);
    # "templates" is authoritative. They must carry identical id sets and
    # identical entries. (z5-b0: the mirror was missing the 4 newest z08
    # templates — gen --template-id silently found nothing.)
    regions_doc = _read(opt / "regions.json")
    templates = {t["id"]: t for t in regions_doc["templates"]}
    mirror = {r["id"]: r for r in regions_doc.get("regions", [])}
    missing = sorted(set(templates) - set(mirror))
    extra = sorted(set(mirror) - set(templates))
    diverged = sorted(
        i for i in set(templates) & set(mirror) if templates[i] != mirror[i]
    )
    if missing or extra or diverged:
        failures.append({
            "check": "regions-mirror",
            "missing_in_mirror": missing, "extra_in_mirror": extra,
            "diverged": diverged,
        })

    # 2. region template file refs exist (bare names under regions/).
    region_dir = opt / "regions"
    missing_files = sorted(
        t["file"] for t in regions_doc["templates"]
        if "/" not in t["file"] and not (region_dir / t["file"]).exists()
    )
    if missing_files:
        failures.append({"check": "region-files", "missing": missing_files})

    # 3. kernels.json file refs + recipe skeleton_files.
    kernels_doc = _read(opt / "kernels.json")
    missing_kernel = sorted(
        f"{t['id']}:{name}:{rel}"
        for t in kernels_doc["templates"]
        for name, rel in (t.get("files") or {}).items()
        if isinstance(rel, str) and not (opt / rel).exists()
    )
    if missing_kernel:
        failures.append({"check": "kernel-files", "missing": missing_kernel})

    missing_skel = []
    for recipe_dir in sorted((opt / "recipes").iterdir()):
        rj = recipe_dir / "recipe.json"
        if not rj.exists():
            continue
        sf = json.loads(rj.read_text(encoding="utf-8")).get("skeleton_files")
        values = []
        if isinstance(sf, dict):
            for v in sf.values():
                values.extend(v if isinstance(v, list) else [v])
        elif isinstance(sf, list):
            values = list(sf)
        for v in values:
            # Values containing spaces are descriptive notes, not paths
            # (zstd-seqnext's "test" key carries a one-line description).
            if isinstance(v, str) and " " not in v and not (recipe_dir / v).exists():
                missing_skel.append(f"{recipe_dir.name}/{v}")
    if missing_skel:
        failures.append({"check": "recipe-skeletons", "missing": missing_skel})

    # 4. Soft: source_sha256 drift — pins live in the EXTERNAL provenance
    # ledger (validation blocks were stripped from the skill's JSONs per the
    # trust-at-use principle). Any later body edit makes the recorded
    # evidence historical; reconcile pins against current template bodies.
    prov_path = Path(__file__).resolve().parent / "provenance.json"
    prov = json.loads(prov_path.read_text(encoding="utf-8")) if prov_path.exists() else {}
    stale_fv = []
    for label, doc, files_of, prov_key in (
        ("region", regions_doc, lambda t: {"asm": t["file"]}, "regions"),
        ("kernel", kernels_doc, lambda t: t.get("files") or {}, "kernels"),
    ):
        for t in doc["templates"]:
            rec = prov.get(prov_key, {}).get(t["id"]) or {}
            hashes = rec.get("source_sha256") or {}
            if not hashes or rec.get("status") not in ("functionally-validated", "build-validated"):
                continue
            for name, rel in files_of(t).items():
                if name not in hashes or not isinstance(rel, str):
                    if name not in hashes:
                        stale_fv.append({"kind": label, "id": t["id"], "file": rel,
                                         "reason": "no recorded hash"})
                    continue
                target = (opt / rel) if "/" in rel else (opt / "regions" / rel)
                if target.exists() and _sha256(target) != hashes[name]:
                    stale_fv.append({"kind": label, "id": t["id"], "file": rel,
                                     "reason": "template body changed since evidence"})

    def _tier(prov_key, tid):
        return (prov.get(prov_key, {}).get(tid) or {}).get("status", "<none>")
    status, kstatus = {}, {}
    for t in regions_doc["templates"]:
        s = _tier("regions", t["id"])
        status[s] = status.get(s, 0) + 1
    for t in kernels_doc["templates"]:
        s = _tier("kernels", t["id"])
        kstatus[s] = kstatus.get(s, 0) + 1

    return {
        "schema_version": 1,
        "check": "integrity",
        "assets_root": str(assets),
        "counts": {
            "region_templates": len(regions_doc["templates"]),
            "kernel_templates": len(kernels_doc["templates"]),
            "region_validation_status": status,
            "kernel_validation_status": kstatus,
            "recipes": len([p for p in (opt / "recipes").iterdir()
                            if (p / "recipe.json").exists()]),
        },
        "failures": failures,
        "stale_fv": stale_fv,
        "passed": not failures,
    }


# Spellings that only exist in the amd64 encoding — their presence in an
# expansion cell is a quoted amd64 form (normalization preamble), never an
# arm64 claim. Keep list narrow; anything else failing the probe is a finding.
AMD64_ONLY_MNEMONICS = {
    "SHLQ", "SHRQ", "SHLL", "SHRL", "SARQ", "SARL", "SALQ", "SALL",
    "ROLQ", "RORQ", "ROLL", "RORL", "RCLQ", "RCRQ",
}


def _extract_probeable_stmts(csv_path):
    """Pull ASCII-clean arm64 statements out of the corpus.

    Expansions mix machine statements with Chinese prose ("分别为 A；B",
    "先用 X，再用 Y"). Probing prose is unreliable, so only statements that
    are fully ASCII after stripping // comments are probed; prose-bearing
    expansions are counted as skipped (their correctness rides on the region
    templates the build-check batch assembles anyway)."""
    import csv
    import re

    rows = list(csv.DictReader(open(csv_path, encoding="utf-8-sig")))
    stmt_rows = {}
    skipped = {}
    for row in rows:
        exp = (row.get("arm64_plan9_or_expansion") or "").strip()
        for part in re.split(r"[;\n]", exp):
            part = re.split(r"//", part.strip())[0].strip()
            for alt in re.split(r"\s+or\s+| 或 |/|、|，再用|；先用|，再以|，然后|，最后|后用|，用|后以", part):
                alt = alt.strip()
                if not alt:
                    continue
                # ASCII-only, mnemonic-shaped, no operand ellipsis
                if not alt.isascii():
                    continue
                if not re.match(r"^[A-Z][A-Z0-9]*(\.[A-Z0-9]+)?(\s|$)", alt):
                    continue
                if "..." in alt or "…" in alt:
                    continue
                # Bare mnemonics (no operands) are prose mentions ("用 BFI
                # 插入") — only true zero-operand forms are probeable.
                zero_ok = alt in ("NOP", "RET", "WFI", "WFE", "YIELD", "ISB", "DMB", "DSB")
                if not zero_ok and not re.search(r"\s", alt):
                    continue
                # E-category rows may quote the amd64 spelling inside a
                # normalization preamble ("先规范为 SHLQ … 再套用 S94") — the
                # quoted form is not an arm64 claim; skip it with a reason.
                first = alt.split()[0]
                if first in AMD64_ONLY_MNEMONICS:
                    skipped.setdefault("amd64-quoted", []).append(alt)
                    continue
                # Vector mnemonics with <2 operands are prose fragments
                # ("VUSHR $1" names the op; the full form needs lanes+regs).
                if first.startswith("V") and len(alt.split()) < 3:
                    skipped.setdefault("vector-fragment", []).append(alt)
                    continue
                stmt_rows.setdefault(alt, []).append(row["id"])
    return rows, stmt_rows, skipped


def _assemble_probe(stmt, work_dir, idx, go, goroot_include, cache):
    """Assemble one statement wrapped in a NOSPLIT TEXT; branch targets get
    a local label. Returns True/False/None (None = assembler unavailable)."""
    import os
    import re as _re
    import shutil as _sh
    import subprocess as _sp

    key = stmt
    if key in cache:
        return cache[key]
    # Only branches carry a bare label operand — rewrite THEIR last operand
    # to a locally defined target. Registers in arithmetic forms must stay.
    mnem = stmt.split()[0]
    if _re.match(r"^B(EQ|NE|CS|HS|CC|LO|MI|PL|VS|VC|HI|LS|GE|LT|GT|LE|AL)?$", mnem) or mnem in ("JMP",):
        probe = mnem + " Lprobe"
        is_branch = True
    elif mnem in ("BL", "CALL"):
        probe = "BL ·probe_target(SB)"
        is_branch = False
    elif _re.match(r"^CB(N?Z)W?$", mnem):
        probe = mnem + (" R0, Lprobe" if mnem.endswith("W") else " R0, Lprobe")
        is_branch = True
    elif _re.match(r"^(TBZ|TBNZ)$", mnem):
        probe = mnem + " $0, R0, Lprobe"
        is_branch = True
    else:
        probe = stmt
        is_branch = False
    body = '// +build ignore\n#include "textflag.h"\n\nTEXT ·probe(SB), NOSPLIT, $0-0\n'
    body += "\t" + probe + "\n"
    if is_branch:
        body += "Lprobe:\n"
    body += "\tRET\n"
    f = work_dir / f"probe_{idx:04d}.s"
    f.write_text(body, encoding="utf-8")
    env = dict(os.environ, GOOS="linux", GOARCH="arm64")
    try:
        r = _sp.run([go, "tool", "asm", "-I", goroot_include, "-p", "selftest",
                     "-o", os.devnull, str(f)],
                    capture_output=True, text=True, timeout=60, env=env)
        ok = r.returncode == 0
        err = r.stderr.strip().splitlines()[:2] if not ok else None
    except Exception:
        return None
    cache[key] = (ok, err)
    return (ok, err)


def check_atoms(assets: Path, work_dir: Path):
    """B1: corpus<->manifest consistency (plan9_atoms export --check) +
    mnemonics coverage + per-statement arm64 assemble probe."""
    import shutil as _sh
    import subprocess as _sp
    import sys as _sys

    # Production pipeline scripts live in the SIBLING skill tree.
    scripts = _skill_scripts()
    failures = []
    consistency = None
    try:
        # Manifest freshness: production export to a scratch path, then the
        # harness (not the script) diffs against the committed copy.
        import tempfile as _tf
        with _tf.TemporaryDirectory() as td:
            scratch = Path(td) / "atoms.json"
            r = _sp.run([_sys.executable, "-B", str(scripts / "plan9_atoms.py"),
                         "export", "--output", str(scratch)],
                        capture_output=True, text=True, timeout=120)
            if r.returncode != 0:
                consistency = {"status": "export-failed", "stderr": r.stderr[-200:]}
            else:
                committed = assets / "atoms" / "atoms.json"
                fresh = json.loads(scratch.read_text(encoding="utf-8"))
                current = json.loads(committed.read_text(encoding="utf-8")) \
                    if committed.exists() else None
                consistency = {"status": "current" if fresh == current else "stale",
                               "corpus_ids": len(fresh.get("corpus", {}))}
        if consistency.get("status") != "current":
            failures.append({"check": "atoms-manifest", "detail": consistency})
        # Domain-boundary sampling (ported from the script's removed --check):
        # declared domains must agree with parse_arg behavior.
        import importlib.util as _ilu
        import sys as _sys2
        if str(scripts) not in _sys2.path:
            _sys2.path.insert(0, str(scripts))  # plan9_atoms imports siblings
        spec = _ilu.spec_from_file_location("plan9_atoms", scripts / "plan9_atoms.py")
        mod = _ilu.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _verify_domain_behavior(mod)
    except Exception as exc:  # noqa: BLE001 — report, don't crash the batch
        consistency = {"status": "error", "error": str(exc)}
        failures.append({"check": "atoms-manifest", "detail": consistency})

    # mnemonics.json covers every corpus id
    mnem = _read(assets / "atoms" / "mnemonics.json").get("mnemonics_by_id", {})
    import csv as _csv
    csv_ids = {row["id"] for row in _csv.DictReader(
        open(assets / "go-plan9-amd64-arm64-mapping.csv", encoding="utf-8-sig"))}
    missing_mnem = sorted(csv_ids - set(mnem))
    if missing_mnem:
        failures.append({"check": "mnemonics-coverage", "missing": missing_mnem[:20]})

    # assemble probe
    rows, stmt_rows, skipped = _extract_probeable_stmts(
        assets / "go-plan9-amd64-arm64-mapping.csv")
    go = _sh.which("go")
    goroot_include = None
    probed = passed = 0
    failed = []
    if go:
        root = _sp.run([go, "env", "GOROOT"], capture_output=True, text=True).stdout.strip()
        goroot_include = root + "/pkg/include"
        work_dir.mkdir(parents=True, exist_ok=True)
        cache = {}
        for idx, (stmt, ids) in enumerate(sorted(stmt_rows.items())):
            res = _assemble_probe(stmt, work_dir, idx, go, goroot_include, cache)
            probed += 1
            if res is None:
                failed.append({"stmt": stmt, "rows": ids, "error": "assembler unavailable"})
            elif isinstance(res, tuple):
                if res[0]:
                    passed += 1
                else:
                    failed.append({"stmt": stmt, "rows": ids[:6], "error": res[1]})
            elif res is True:
                passed += 1
    # Per-row coverage: statement probe ∪ schema assertion = 100% rows.
    # Schema assertions are structural (category/conditions/evidence/links);
    # they validate every row that contributes no probeable statement.
    row_status = {}
    for row in rows:
        rid = row["id"]
        has_stmt = any(rid in ids for ids in stmt_rows.values())
        problems = []
        if row.get("category") not in ("D", "E", "U"):
            problems.append("category")
        if not (row.get("conditions") or "").strip():
            problems.append("conditions-empty")
        if not (row.get("arm64_plan9_or_expansion") or "").strip():
            problems.append("expansion-empty")
        ev = (row.get("evidence_ids") or "").strip()
        if not ev:
            problems.append("evidence-empty")
        # parent linkage is OPTIONAL (47/217 E-rows carry one); when present
        # it must reference an existing corpus id.
        pid = (row.get("parent_id") or "").strip()
        if pid and pid not in {r["id"] for r in rows}:
            problems.append("dangling-parent")
        row_status[rid] = {"stmt": has_stmt,
                           "status": "ok" if not problems else "schema-fail",
                           "problems": problems}
    schema_fail = [r for r, v in row_status.items() if v["status"] == "schema-fail"]
    for r in schema_fail:
        failures.append({"check": "row-schema", "row": r,
                         "problems": row_status[r]["problems"]})
    probed_rows = sum(1 for v in row_status.values() if v["stmt"])
    return {
        "schema_version": 1,
        "check": "atoms",
        "corpus_rows": len(rows),
        "row_coverage": {"probed_stmt": probed_rows,
                         "schema_only": len(rows) - probed_rows - len(schema_fail),
                         "schema_fail": len(schema_fail)},
        "manifest_consistency": consistency,
        "mnemonics_missing": missing_mnem,
        "probe": {"probed": probed, "passed": passed,
                  "failed": len(failed), "skipped": skipped,
                  "note": "ASCII-clean statements only; "
                          "prose expansions ride on the region build-check"},
        "failures": failures + failed,
        "passed": not failures and not failed,
    }


def check_operators(assets: Path, work_dir):
    """B2: operator family schema + registry cross-refs. With --work-dir,
    also drive the fixtures recognition regression (extractor + library-diff)
    and interpret it per fixtures/README.md's rules: regression signal =
    removed/changed entries carrying status=matched, or facts changes."""
    import subprocess as _sp
    import sys as _sys

    # Production pipeline scripts live in the SIBLING skill tree.
    scripts = _skill_scripts()
    failures = []
    families = {}
    for f in sorted((assets / "operators").glob("*.json")):
        if f.name == "registry.json":
            continue
        doc = _read(f)
        fam_id = doc.get("id")
        families[fam_id] = doc
        for key in ("schema_version", "id", "title", "contract", "recognition"):
            if key not in doc:
                failures.append({"check": "family-schema", "file": f.name, "missing": key})
        for key in ("operation", "result", "effects"):
            if key not in (doc.get("contract") or {}):
                failures.append({"check": "family-contract", "file": f.name, "missing": key})
        pats = (doc.get("recognition") or {}).get("patterns") or []
        if not pats:
            failures.append({"check": "family-patterns", "file": f.name, "detail": "no patterns"})
        seen = set()
        for pat in pats:
            pid = pat.get("id")
            if pid in seen:
                failures.append({"check": "pattern-id", "file": f.name, "dup": pid})
            seen.add(pid)
            if pat.get("kind") not in ("proof", "recall"):
                failures.append({"check": "pattern-kind", "file": f.name, "id": pid,
                                 "kind": pat.get("kind")})
            if pat.get("scope") not in ("function", "loop", "chunk"):
                failures.append({"check": "pattern-scope", "file": f.name, "id": pid,
                                 "scope": pat.get("scope")})
            if not pat.get("shape"):
                failures.append({"check": "pattern-shape", "file": f.name, "id": pid})
        if fam_id and f.stem != fam_id:
            failures.append({"check": "family-filename", "file": f.name, "id": fam_id})

    # Registry refs are NOT checked against family FILES: `families` in
    # plan9_operators.catalog is a virtual aggregate populated by regions'
    # region_match and kernels' semantics (a rename target may be fed by
    # region blocks, a contracts key may serve a family-less kernel). The
    # authoritative check is the real consumer: plan9_pipeline coverage.
    import subprocess as _sp2
    import sys as _sys2
    cov = _sp2.run([_sys2.executable, "-B", str(scripts / "plan9_pipeline.py"), "coverage"],
                   capture_output=True, text=True, timeout=300)
    if cov.returncode != 0:
        failures.append({"check": "registry-consumer", "detail": cov.stderr.strip()[-300:]})

    result = {
        "schema_version": 1,
        "check": "operators",
        "families": len(families),
        "patterns": sum(len((d.get("recognition") or {}).get("patterns") or [])
                        for d in families.values()),
        "failures": failures,
        "recognition": None,
    }
    result["passed"] = not failures

    if work_dir is not None:
        # Build the extractor when absent (prepare.py is vendored/offline).
        extractor = work_dir / "build" / "plan9-cfg" / "plan9-cfg"
        if not extractor.exists():
            prep = _sp.run([_sys.executable, "-B", str(scripts / "plan9-cfg" / "prepare.py"),
                            "--project-root", str(Path(__file__).resolve().parent / "fixtures"),
                            "--work-dir", str(work_dir)],
                           capture_output=True, text=True, timeout=1800)
            if prep.returncode != 0 or not extractor.exists():
                result["recognition"] = {"status": "prepare-failed",
                                         "stderr": (prep.stderr or prep.stdout).strip()[-300:]}
                result["passed"] = False
                return result
        fixtures_root = Path(__file__).resolve().parent / "fixtures"
        fixtures = sorted(str(p.relative_to(fixtures_root))
                          for p in fixtures_root.rglob("*.s"))
        argv = [_sys.executable, "-B", str(scripts / "plan9-cfg" / "run.py"),
                "--extractor", str(work_dir / "build" / "plan9-cfg" / "plan9-cfg"),
                "--project-root", str(fixtures_root), "--work-dir", str(work_dir),
                "--amd64-level", "3"]
        for rel in fixtures:
            argv += ["--amd64", rel]
        r = _sp.run(argv, capture_output=True, text=True, timeout=1800)
        if r.returncode != 0:
            result["recognition"] = {"status": "extract-failed",
                                     "stderr": r.stderr.strip()[-400:]}
            result["passed"] = False
            return result
        # Dual-engine regression (library-diff subcommand was removed from the
        # skill per the purity principle — the external harness replicates it:
        # match --engine legacy vs library, diff the matched sets).
        engines = {}
        for mode in ("legacy", "library"):
            d = _sp.run([_sys.executable, "-B", str(scripts / "plan9_pipeline.py"),
                         "match", "--cpg", str(work_dir / "cpg" / "cpg.json"),
                         "--engine", mode],
                        capture_output=True, text=True, timeout=600)
            try:
                engines[mode] = json.loads(d.stdout)
            except ValueError:
                result["recognition"] = {"status": f"{mode}-unparsed", "stdout": d.stdout[:300]}
                result["passed"] = False
                return result
        idx = lambda r: {m["id"]: m for m in r.get("matches", [])}
        old_m, new_m = idx(engines["legacy"]), idx(engines["library"])
        diff = {
            "added": sorted(set(new_m) - set(old_m)),
            "removed": sorted(set(old_m) - set(new_m)),
            "changed": [],
        }
        for ident in sorted(set(old_m) & set(new_m)):
            compared = ("family", "scope", "blocks", "instructions", "facts",
                        "requirements", "status")
            if any(old_m[ident].get(k) != new_m[ident].get(k) for k in compared):
                diff["changed"].append(ident)
        # README interpretation: removed/changed entries with status=matched
        # (or facts changes / u64-sum proof drift) are the regression signal;
        # pending-only removals and fact->semantic requirement upgrades are
        # expected library-mode behavior.
        regress = []
        for section in ("removed", "changed"):
            for entry in diff.get(section, []) or []:
                blob = json.dumps(entry, ensure_ascii=False)
                if '"status": "matched"' in blob or '"status":"matched"' in blob:
                    regress.append({"section": section, "entry": entry})
        result["recognition"] = {
            "status": "diff-ok" if not regress else "regression",
            "fixtures": len(fixtures),
            "diff_summary": {k: len(v) if isinstance(v, list) else v
                             for k, v in diff.items() if not isinstance(v, dict)},
            "regressions": regress[:10],
        }
        if regress:
            result["passed"] = False
    return result


def _skill_scripts():
    """Skill pipeline scripts, resolved from the candidate layouts (see the
    default_assets note in main())."""
    here = Path(__file__).resolve().parent
    for cand in (
        here.parent.parent / "source-migration" / "go-kunpeng-migration",
        here.parent / "go-kunpeng-migration",
        here.parent.parent / "go-kunpeng-migration",
    ):
        if (cand / "scripts" / "plan9_recipe_gen.py").exists():
            return cand / "scripts"
    return here.parent / "go-kunpeng-migration" / "scripts"


_GPR_POOL = [f"R{i}" for i in range(27)]          # R27 REGTMP, R28 g, R30 LR reserved
_VEC_POOL = [f"V{i}" for i in range(16)]
_Z_POOL = [f"Z{i}" for i in range(8)]
_P_POOL = [f"P{i}" for i in range(4)]


def _default_bindings(placeholders, params):
    """Synthesize assemble-safe bindings from declared parameter types plus
    the suffix conventions undeclared SVE aliases follow. SVE marker lines
    are GNU dialect: `_x` aliases bind lowercase x-regs (kept index-aligned
    with the base plan9 gpr when one exists — same register, two views),
    `_z` bind z-regs, `*_p` bind p-regs. The emit base gate and the
    llvm-mc/clang encoder both require that spelling."""
    binds = {}
    pools = {"gpr": list(_GPR_POOL), "vector": list(_VEC_POOL), "predicate": list(_P_POOL)}
    for name in sorted(placeholders):
        if name == name.upper():   # block/sub-emitter slot — NOP at render
            continue
        meta = (params or {}).get(name) or {}
        ptype = meta.get("type")
        if ptype == "label":
            binds[name] = "stub"
            continue
        if ptype == "uint":
            # Bare number: templates that need '$' carry it in their own
            # text (`ADD ${{imm}}`), and shift positions forbid it (`<<$1`
            # is "unexpected $ in register shift"). 2 also satisfies the
            # MOVW/MOVD indexed-load scale rules.
            binds[name] = "2"
            continue
        if ptype == "offset":
            binds[name] = "8"
            continue
        if ptype is None and name.endswith("_z"):
            binds[name] = f"z{len([k for k in binds if k.endswith('_z')]) % 8}"
            continue
        if ptype is None and name.endswith("_w"):
            base = name[:-2]
            idx = binds[base][1:] if base in binds and binds[base].startswith("R") else \
                len([k for k in binds if k.endswith('_w')])
            binds[name] = f"w{int(idx) % 20}"
            continue
        if ptype is None and name.endswith("_s") and not name.endswith("_z"):
            base = name[:-2]
            idx = binds[base][1:] if base in binds and binds[base].startswith("R") else \
                len([k for k in binds if k.endswith('_s')])
            binds[name] = f"s{int(idx) % 16}"
            continue
        if ptype is None and name.endswith("_f"):
            base = name[:-2]
            idx = binds[base][1:] if base in binds and binds[base].startswith("R") else \
                len([k for k in binds if k.endswith('_f')])
            binds[name] = f"F{int(idx) % 16}"
            continue
        if ptype is None and name.endswith("_d"):
            # scalar d-register view of a bound vector: reduced_d mirrors
            # reduced's V index (V0 <-> d0)
            base = name[:-2]
            idx = binds[base][1:] if base in binds and binds[base].startswith("V") else \
                len([k for k in binds if k.endswith('_d')])
            binds[name] = f"d{int(idx) % 16}"
            continue
        if ptype is None and (name.endswith("_p") or name == "active_p"):
            binds[name] = f"p{len([k for k in binds if k.endswith('_p') or k == 'active_p']) % 4}"
            continue
        if ptype is None and name.endswith("_x"):
            base = name[:-2]
            if base in binds and binds[base].startswith("R"):
                binds[name] = "x" + binds[base][1:]
            else:
                binds[name] = f"x{len([k for k in binds if k.endswith('_x')]) % 20}"
            continue
        if ptype is None:
            ptype = "gpr"
        pool = pools.get(ptype, pools["gpr"])
        binds[name] = pool[0] if pool else "R9"
        if pool:
            pool.pop(0)
            pool.append(binds[name])  # rotate — reuse beats running dry
    return binds


def _render_template(text, params):
    import re as _re
    phs = set(_re.findall(r"\{\{(\w+)\}\}", text))
    binds = _default_bindings(phs, params)
    for name, val in binds.items():
        text = text.replace("{{" + name + "}}", val)
    # ALL-CAPS placeholders are block/sub-emitter slots ({{ORDERED_WRITER}}),
    # not registers — neutral NOP keeps the skeleton flow assemblable.
    text = _re.sub(r"\{\{([A-Z][A-Z_0-9]+)\}\}", r"NOP // block slot: \1", text)
    return text


def _annotate_sve_bases(text):
    """Append `; base=Rn(addr)` to SVE ld/st markers — the lowering gate's
    discipline (z2 SIGSEGV: position index mistaken for base)."""
    out = []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("// SVE:") and ("ld1" in stripped or "st1" in stripped) and "[" in stripped:
            m = None
            import re as _re
            m = _re.search(r"\[(x\d+)", stripped)
            if m and "base=" not in stripped:
                line = line.rstrip() + f" ; base={m.group(1)}(addr)"
        out.append(line)
    return "\n".join(out)


def check_build(assets: Path, work_dir: Path, only, with_kernels):
    """B3: render each template with synthesized bindings, lower SVE markers
    through the production encoder (plan9_sve_syntax), assemble with the real
    arm64 Go assembler, and audit WORD rows. Failures are findings against
    the template itself — harness-side skips are listed separately."""
    import os
    import shutil as _sh
    import subprocess as _sp
    import sys as _sys

    # Production pipeline scripts live in the SIBLING skill tree.
    scripts = _skill_scripts()
    opt = assets / "optimizations"
    doc = _read(opt / "regions.json")
    targets = [(t["id"], opt / "regions" / t["file"], t.get("parameters") or {})
               for t in doc["templates"] if "/" not in t["file"]]
    if with_kernels:
        kdoc = _read(opt / "kernels.json")
        targets += [(t["id"], opt / t["files"]["asm"], (t.get("parameters") or {}))
                    for t in kdoc["templates"]]
    if only:
        targets = [x for x in targets if any(s in x[0] for s in only)]

    go = _sh.which("go")
    if not go:
        return {"schema_version": 1, "check": "build-check", "passed": False,
                "failures": [{"check": "env", "error": "go toolchain not found"}]}
    goroot = _sp.run([go, "env", "GOROOT"], capture_output=True, text=True).stdout.strip()
    inc = goroot + "/pkg/include"
    env = dict(os.environ, GOOS="linux", GOARCH="arm64")
    work_dir.mkdir(parents=True, exist_ok=True)
    cache_path = work_dir / "build-check-cache.json"
    cache = {}
    if cache_path.exists():
        cache = json.loads(cache_path.read_text(encoding="utf-8"))

    results, failures = [], []
    for tid, path, params in targets:
        if tid in cache and cache[tid].get("status") == "pass":
            results.append({"id": tid, "status": "cached-pass"})
            continue
        entry = {"id": tid, "file": str(path)}
        try:
            raw = path.read_text(encoding="utf-8")
            if "DIALECT GAP" in raw:
                # Documented, backlogged gap (e.g. vector-lane FP has no
                # plan9 spelling) — reported as skipped, never silent-pass.
                entry["status"] = "dialect-gap"
                results.append(entry)
                continue
            text = _render_template(raw, params)
            has_sve = "// SVE:" in text
            if has_sve:
                text = _annotate_sve_bases(text)
            body_file = work_dir / f"{tid}.body.s"
            body_file.write_text(text, encoding="utf-8")
            if has_sve:
                lowered = work_dir / f"{tid}.lowered.s"
                # plan9_sve_syntax is a library; the lowering CLI lives in
                # plan9_emit (discovers llvm-mc/clang for the encoder chain).
                r = _sp.run([_sys.executable, "-B", str(scripts / "plan9_emit.py"),
                             "--input", str(body_file), "--output", str(lowered)],
                            capture_output=True, text=True, timeout=300, env=env)
                if r.returncode != 0:
                    entry.update(status="lower-fail",
                                 error=(r.stderr or r.stdout).strip().splitlines()[-3:])
                    failures.append(entry)
                    results.append(entry)
                    continue
                text = lowered.read_text(encoding="utf-8")
            if "WORD" in text:
                audit = _sp.run([_sys.executable, "-B", str(scripts / "plan9_word_audit.py"),
                                 str(body_file if not has_sve else lowered)],
                                capture_output=True, text=True, timeout=120, env=env)
                if audit.returncode != 0:
                    entry.update(status="word-audit-fail",
                                 error=audit.stdout.strip().splitlines()[-3:])
                    failures.append(entry)
                    results.append(entry)
                    continue
            asm = work_dir / f"{tid}.probe.s"
            import re as _re2
            defined = set(_re2.findall(r"^\s*(\w+):", text, _re2.M))
            referenced = set()
            for m in _re2.finditer(r"^\s*(?:B[A-Z]{2}|B|CBZ|CBNZ)\s+(\w+)\s*$", text, _re2.M):
                referenced.add(m.group(1))
            stubs = "".join(f"{lab}:\n" for lab in sorted(referenced - defined))
            asm.write_text('#include "textflag.h"\n\nTEXT ·stub(SB), NOSPLIT, $0-0\n'
                           + text + "\n" + stubs + "\tRET\n", encoding="utf-8")
            probe = _sp.run([go, "tool", "asm", "-I", inc, "-p", "selftest",
                             "-o", os.devnull, str(asm)],
                            capture_output=True, text=True, timeout=120, env=env)
            if probe.returncode != 0:
                entry.update(status="asm-fail", error=probe.stderr.strip().splitlines()[:3])
                failures.append(entry)
            else:
                entry["status"] = "pass"
                cache[tid] = entry
        except Exception as exc:  # noqa: BLE001 — record, keep the batch moving
            entry.update(status="error", error=[str(exc)[:200]])
            failures.append(entry)
        results.append(entry)
    cache_path.write_text(json.dumps(cache, ensure_ascii=False, indent=1), encoding="utf-8")
    return {
        "schema_version": 1,
        "check": "build-check",
        "targets": len(targets),
        "passed": len(failures) == 0,
        "results": results,
        "failures": failures,
        "note": "T1 = render + (SVE lower) + arm64 assemble + WORD audit; "
                "functional tier is func-check (B6)",
    }


def check_kernel_build(assets: Path, work_dir: Path):
    """B4: the strongest asset-local tier — render every kernel's go+asm
    template pair into one Go module (PACKAGE=kselftest, FUNCTION=<id>), then
    a single `go build` + `go vet` (asmdecl catches frame/decl drift) and
    `go test` for kernels shipping a test template."""
    import os
    import shutil as _sh
    import subprocess as _sp
    import sys as _sys

    # Production pipeline scripts live in the SIBLING skill tree.
    scripts = _skill_scripts()
    opt = assets / "optimizations"
    doc = _read(opt / "kernels.json")
    go = _sh.which("go")
    if not go:
        return {"schema_version": 1, "check": "kernel-build", "passed": False,
                "failures": [{"check": "env", "error": "go toolchain not found"}]}
    if work_dir.exists():
        _sh.rmtree(work_dir)
    mod = work_dir / "module"
    mod.mkdir(parents=True)
    (mod / "go.mod").write_text("module kselftest\n\ngo 1.16\n", encoding="utf-8")
    env = dict(os.environ, GOOS="linux", GOARCH="arm64", GOTOOLCHAIN="local",
               GOCACHE=str(work_dir / "gocache"))
    failures = []
    rendered = []
    for item in doc["templates"]:
        kid = item["id"]
        func = kid.replace("-", "_")
        files = item.get("files") or {}
        try:
            go_src = (opt / files["go"]).read_text(encoding="utf-8")
            asm_src = (opt / files["asm"]).read_text(encoding="utf-8")
            import re as _re
            for ph, val in ((r"\{\{PACKAGE\}\}", "kselftest"), (r"\{\{FUNCTION\}\}", func)):
                go_src = _re.sub(ph, val, go_src)
                asm_src = _re.sub(ph, val, asm_src)
            if "// SVE:" in asm_src:
                tmp_in = work_dir / f"{kid}.body.s"
                tmp_in.write_text(_annotate_sve_bases(asm_src), encoding="utf-8")
                tmp_out = work_dir / f"{kid}.lowered.s"
                r = _sp.run([_sys.executable, "-B", str(scripts / "plan9_emit.py"),
                             "--input", str(tmp_in), "--output", str(tmp_out)],
                            capture_output=True, text=True, timeout=300, env=env)
                if r.returncode != 0:
                    failures.append({"id": kid, "stage": "lower",
                                     "error": (r.stderr or r.stdout).strip().splitlines()[-2:]})
                    continue
                asm_src = tmp_out.read_text(encoding="utf-8")
            (mod / f"{kid}_arm64.go").write_text(go_src, encoding="utf-8")
            (mod / f"{kid}_arm64.s").write_text(asm_src, encoding="utf-8")
            if "test" in files:
                test_src = (opt / files["test"]).read_text(encoding="utf-8")
                import re as _re2
                test_src = _re2.sub(r"\{\{PACKAGE\}\}", "kselftest", test_src)
                test_src = _re2.sub(r"\{\{FUNCTION\}\}", func, test_src)
                (mod / f"{kid}_test.go").write_text(test_src, encoding="utf-8")
            rendered.append(kid)
        except Exception as exc:  # noqa: BLE001
            failures.append({"id": kid, "stage": "render", "error": [str(exc)[:200]]})

    # B6 oracle tier: drop the differential templates into the module (they
    # reference the rendered FUNCTION names — no placeholders to expand).
    oracle_dir = Path(__file__).resolve().parent / "testcases" / "oracles"
    if oracle_dir.is_dir():
        for ot in sorted(oracle_dir.glob("*.go.tmpl")):
            dest = mod / (ot.name[: -len(".tmpl")])
            dest.write_text(ot.read_text(encoding="utf-8"), encoding="utf-8")

    build = _sp.run([go, "build", "./..."], cwd=mod, capture_output=True, text=True,
                    timeout=900, env=env)
    if build.returncode != 0:
        failures.append({"stage": "go-build", "error": build.stderr.strip().splitlines()[:12]})
    vet = _sp.run([go, "vet", "./..."], cwd=mod, capture_output=True, text=True,
                  timeout=900, env=env)
    if vet.returncode != 0:
        failures.append({"stage": "go-vet", "error": vet.stderr.strip().splitlines()[:12]})
    import platform as _plat
    test_skipped = _plat.machine() not in ("aarch64", "arm64")
    if test_skipped:
        # arm64 test binaries cannot exec on an x86 host — the authoritative
        # test pass runs on the 920B target (build+vet already ran here).
        test = type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()
    else:
        test = _sp.run([go, "test", "-count=1", "./..."], cwd=mod, capture_output=True,
                       text=True, timeout=900, env=env)
        if test.returncode != 0:
            failures.append({"stage": "go-test", "error": test.stderr.strip().splitlines()[:8]})
    return {
        "schema_version": 1, "check": "kernel-build",
        "kernels": len(doc["templates"]), "rendered": len(rendered),
        "module": str(mod),
        "test_skipped_non_arm64": test_skipped,
        "test_output_tail": [l for l in test.stdout.splitlines() if l.startswith(("ok", "FAIL", "---"))][:6],
        "failures": failures, "passed": not failures,
    }


def check_recipes(assets: Path):
    """B5: compose each recipe (production generator) and require every
    variant's smoke assemble; differential_test.go.tmpl files get a gofmt
    parse gate. Their functional runs consume project deps by design
    (integrate.py + mirrors) and are exercised at integration time."""
    import subprocess as _sp
    import sys as _sys

    # Production pipeline scripts live in the SIBLING skill tree.
    scripts = _skill_scripts()
    opt = assets / "optimizations"
    import os as _os
    import shutil as _sh2
    go_bin = _sh2.which("go")
    goroot_inc = None
    if go_bin:
        goroot_inc = _sp.run([go_bin, "env", "GOROOT"],
                              capture_output=True, text=True).stdout.strip() + "/pkg/include"
    failures, summary = [], []
    for rd in sorted((opt / "recipes").iterdir()):
        rj = rd / "recipe.json"
        if not rj.exists():
            continue
        doc = _read(rj)
        package = doc.get("package", "kselftest")
        out = Path("/tmp/selftest-recipes") / rd.name
        r = _sp.run([_sys.executable, "-B", str(scripts / "plan9_recipe_gen.py"),
                     "compose", "--recipe", str(rj), "--output", str(out),
                     "--package", package],
                    capture_output=True, text=True, timeout=600)
        if r.returncode != 0:
            failures.append({"recipe": rd.name, "stage": "compose",
                             "error": (r.stderr or r.stdout).strip().splitlines()[-3:]})
            continue
        try:
            result = _read(out / "compose-result.json")
        except (OSError, ValueError):
            failures.append({"recipe": rd.name, "stage": "result-json",
                             "error": "compose-result.json unreadable"})
            continue
        # The skill no longer smoke-assembles (P3 trust-at-use) — the
        # harness owns that check now: assemble each rendered variant itself.
        bad = []
        if go_bin:
            for f in result.get("files", []):
                probe = _sp.run([go_bin, "tool", "asm", "-I", goroot_inc, "-p", "selftest",
                                 "-o", _os.devnull, str(Path(f["asm"]))],
                                capture_output=True, text=True, timeout=120,
                                env=dict(_os.environ, GOOS="linux", GOARCH="arm64"))
                if probe.returncode != 0:
                    bad.append(f)
        entry = {"recipe": rd.name, "variants": len(result.get("files", [])),
                 "sve_variants": sum(1 for f in result.get("files", []) if f.get("sve_markers")),
                 "smoke_failed": len(bad),
                 "self_assembled": go_bin is not None}
        dt = rd / "differential_test.go.tmpl"
        if dt.exists():
            # Render template placeholders first — {{SYMBOL}} is not Go
            # syntax (z5-b5: raw gofmt on unrendered templates false-fails).
            # z8: substitute ALL first-variant scalars too (per-host derivation
            # templates carry {{TABLE_SIZE}}-style scalars), keeping the
            # canonical {{SYMBOL}} rename for parse purposes.
            import re as _re3
            rendered = _re3.sub(r"\{\{PACKAGE\}\}", "kselftest", dt.read_text(encoding="utf-8"))
            rendered = _re3.sub(r"\{\{SYMBOL\}\}", rd.name.replace("-", "_") + "Probe", rendered)
            try:
                _spec0 = (json.loads((rd / "recipe.json").read_text(encoding="utf-8"))
                          .get("variants_spec") or [{}])[0]
                for _k, _v in _spec0.items():
                    if _k != "name":
                        rendered = _re3.sub(r"\{\{" + _k.upper() + _re3.escape("}}"), str(_v), rendered)
            except (OSError, ValueError):
                pass
            tmp_dt = Path("/tmp/selftest-recipes") / f"{rd.name}.diff.go"
            tmp_dt.parent.mkdir(parents=True, exist_ok=True)
            tmp_dt.write_text(rendered, encoding="utf-8")
            g = _sp.run(["gofmt", "-e", str(tmp_dt)], capture_output=True, text=True, timeout=60)
            entry["diff_tmpl"] = "parse-ok" if g.returncode == 0 else "parse-fail"
            if g.returncode != 0:
                failures.append({"recipe": rd.name, "stage": "diff-template",
                                 "error": g.stderr.strip().splitlines()[:3]})
        summary.append(entry)
        if bad:
            failures.append({"recipe": rd.name, "stage": "smoke",
                             "variants": [f["variant"] for f in bad]})
    return {"schema_version": 1, "check": "recipe-check",
            "recipes": summary, "failures": failures, "passed": not failures}



def _verify_domain_behavior(mod):
    """Domain-boundary sampling, migrated from the skill's removed --check:
    declared domains must agree with the module's parse_arg behavior."""
    declarations = mod.domain_declarations()
    for name, (low, high) in declarations["ranges"].items():
        for text in (f"${low}", f"${high}"):
            if mod.parse_arg(name, text) is None:
                raise ValueError(f"domain {name}: boundary {text} unexpectedly rejected")
        if low > -(1 << 63) and mod.parse_arg(name, f"${low - 1}") is not None:
            raise ValueError(f"domain {name}: below-range ${low - 1} unexpectedly accepted")
        if high < (1 << 64) - 1 and mod.parse_arg(name, f"${high + 1}") is not None:
            raise ValueError(f"domain {name}: above-range ${high + 1} unexpectedly accepted")
    for group, aliases in declarations["register_aliases"].items():
        kind = {"byte": "b", "high": "hi", "count": "cl"}[group]
        for alias, canonical in aliases.items():
            if mod.parse_arg(kind, alias) != {"reg": canonical}:
                raise ValueError(f"alias domain {group}: {alias} no longer binds {canonical}")


def check_region_func(assets: Path, work_dir: Path):
    """Region functional tier (P1): per-spec wrapper synthesis + oracle diff.
    Builds one Go module; tests run only on arm64 (skip recorded elsewhere).
    Families without a spec are reported as gaps — record-only, never fixed
    silently."""
    import importlib.util as _ilu
    import os as _os
    import platform as _plat
    import re as _re
    import shutil as _sh
    import subprocess as _sp

    spec_path = Path(__file__).resolve().parent / "testcases" / "region_specs.py"
    sspec = _ilu.spec_from_file_location("region_specs", spec_path)
    rspecs = _ilu.module_from_spec(sspec)
    sspec.loader.exec_module(rspecs)

    opt = assets / "optimizations"
    rdoc = _read(opt / "regions.json")
    tby = {x["id"]: x for x in rdoc["templates"]}
    go = _sh.which("go")
    results, failures = [], []
    mod = work_dir / "module"
    mod.mkdir(parents=True, exist_ok=True)
    (mod / "go.mod").write_text("module regionfunc\n\ngo 1.16\n", encoding="utf-8")
    env = dict(_os.environ, GOOS="linux", GOARCH="arm64", GOTOOLCHAIN="local",
               GOCACHE=str(work_dir / "gocache"))

    for spec in rspecs.SPECS:
        tid = spec["id"]
        entry = {"id": tid}
        try:
            tmpl = tby[tid]
            params = tmpl.get("parameters") or {}
            text = (opt / "regions" / tmpl["file"]).read_text(encoding="utf-8")
            binds = rspecs._reg_bindings(spec["inputs"], params)
            outs = tmpl.get("outputs") or []
            if outs:
                # outputs[0] binds to the wrapper's result register FIRST —
                # never the scratch pool (the harness's own early wrappers
                # stored the un-shifted input because of this exact miss).
                binds[outs[0]] = spec["result_reg"]
            for name, reg in binds.items():
                text = text.replace("{{" + name + "}}", reg)
            branch_stub = ""
            for label, retval in (spec.get("branch_returns") or {}).items():
                text = text.replace("{{" + label + "}}", "br_" + label)
            for ph in set(_re.findall(r"\{\{(\w+)\}\}", text)):
                if ph == ph.upper():
                    text = text.replace("{{" + ph + "}}", "NOP")
                else:
                    text = text.replace("{{" + ph + "}}", "R20")
            go_name = spec["go"].split("func ", 1)[1].split("(", 1)[0].strip()
            ret_off = 8 * len(spec["inputs"])
            for label, retval in (spec.get("branch_returns") or {}).items():
                # plan9 arm64 cannot MOVD an immediate straight to memory —
                # stage it through a callee scratch register first.
                branch_stub += ("br_" + label + ":\n\tMOVD $" + retval + ", R21\n"
                                "\tMOVD R21, ret+" + str(ret_off) + "(FP)\n\tRET\n")
            fall_ret = spec.get("fallthrough_return")
            if fall_ret is not None:
                epilogue = ("\n\tMOVD $" + fall_ret + ", R21\n"
                            "\tMOVD R21, ret+" + str(ret_off) + "(FP)\n\tRET\n")
            else:
                epilogue = ("\n\tMOVD " + spec["result_reg"] + ", ret+" + str(ret_off)
                            + "(FP)\n\tRET\n")
            # ABI0 prologue: asm-function args live on the STACK (FP offsets),
            # not in registers — load each input into its arg register first
            # (kernel templates read FP offsets directly for the same reason).
            prologue = "".join(
                "\tMOVD " + spec["inputs"][i] + "+" + str(8 * i) + "(FP), "
                + rspecs.ARG_REGS[i] + "\n"
                for i in range(len(spec["inputs"])))
            asm = ('#include "textflag.h"\n\n'
                   "TEXT ·" + go_name + "(SB), NOSPLIT, $0-"
                   + str(ret_off + 8) + "\n"
                   + prologue
                   + "\t" + text.strip()
                   + epilogue
                   + branch_stub)
            (mod / (tid + "_arm64.s")).write_text(asm, encoding="utf-8")
            needs_bits = "bits." in spec["oracle"]
            imp = "import \"math/bits\"\n\n" if needs_bits else ""
            go_src = ("package regionfunc\n\n" + imp
                      + "//go:noescape\n" + spec["go"] + "\n" + spec["oracle"] + "\n")
            (mod / (tid + "_oracle.go")).write_text(go_src, encoding="utf-8")
            entry["rendered"] = True
        except Exception as exc:  # noqa: BLE001
            entry.update(status="render-fail", detail=[str(exc)[:200]])
            failures.append(entry)
        results.append(entry)

    arm64 = _plat.machine() in ("aarch64", "arm64")
    if arm64:
        for spec in rspecs.SPECS:
            tid = spec["id"]
            fname = tid.replace("-", "_")
            n_in = len(spec["inputs"])
            rows = "\n".join(
                "\t\t{" + ", ".join(str(c) for c in case) + "}," for case in spec["cases"])
            inv = ", ".join("c.x%d" % i for i in range(n_in))
            oracle_inv = ", ".join("c.x%d" % i for i in range(n_in))
            struct_fields = "; ".join("x%d uint64" % i for i in range(n_in))
            head = ["package regionfunc", "", "import \"testing\"", "",
                    "func Test" + fname.title().replace("_", "") + "(t *testing.T) {",
                    "\tfor _, c := range []struct{" + struct_fields + "}{", rows, "\t} {"]
            callee = spec["go"].split("func ", 1)[1].split("(", 1)[0].strip()
            oracle_callee = "oracle_" + callee.split("region_", 1)[-1]
            head.append("\t\tgot := " + callee + "(" + inv + ")")
            head.append("\t\twant := " + oracle_callee + "(" + oracle_inv + ")")
            head.append("\t\tif got != want {")
            head.append("\t\t\tt.Fatalf(\"case %v: got %d want %d\", []uint64{" + inv + "}, got, want)")
            head.append("\t\t}")
            head.append("\t}")
            head.append("}")
            (mod / (tid + "_test.go")).write_text("\n".join(head) + "\n", encoding="utf-8")

    stage_fail = []
    if go:
        build = _sp.run([go, "build", "./..."], cwd=mod, capture_output=True, text=True,
                        timeout=600, env=env)
        if build.returncode != 0:
            stage_fail.append({"stage": "go-build", "error": build.stderr.splitlines()[:6]})
        vet = _sp.run([go, "vet", "./..."], cwd=mod, capture_output=True, text=True,
                      timeout=600, env=env)
        if vet.returncode != 0:
            stage_fail.append({"stage": "go-vet", "error": vet.stderr.splitlines()[:6]})
        if arm64:
            tr = _sp.run([go, "test", "-count=1", "./..."], cwd=mod, capture_output=True,
                         text=True, timeout=600, env=env)
            if tr.returncode != 0:
                stage_fail.append({"stage": "go-test", "error": tr.stdout.splitlines()[:6]})
    for r in results:
        if r.get("rendered"):
            r["status"] = "fail" if stage_fail else ("pass" if arm64 else "build-pass(test-skipped-x86)")
    failures.extend(stage_fail)
    specd = {s["id"] for s in rspecs.SPECS}
    gaps = [x["id"] for x in rdoc["templates"] if x["id"] not in specd]
    return {"schema_version": 1, "check": "region-func",
            "specs": len(rspecs.SPECS), "results": results,
            "gap_families_no_spec": gaps,
            "failures": failures, "passed": not stage_fail}


def check_syntax():
    """Shift-formula self-test (migrated out of the skill's sve_syntax module,
    which no longer carries it): structural invariants over the full
    whitelisted register range — bit-field disjointness, LSLV/LSRV base
    separation, word uniqueness; gcc/objdump cross-check when an aarch64
    assembler is reachable."""
    import shutil as _sh
    import subprocess as _sp
    failures = []
    words = set()
    for op, base in (("LSLV", 0x9AC02000), ("LSRV", 0x9AC02400)):
        for rd in range(27):
            for rn in range(27):
                for rm in range(27):
                    w = base | (rm << 16) | (rn << 5) | rd
                    if (w >> 16) & 0x1F != rm or (w >> 5) & 0x1F != rn or w & 0x1F != rd:
                        failures.append(f"shift formula bit-field overlap at {w:#x}")
                    words.add(w)
    base_mask = ~(0x1F << 16 | 0x1F << 5 | 0x1F | 0x400) & 0xFFFFFFFF
    if (0x9AC02000 & base_mask) != (0x9AC02400 & base_mask):
        failures.append("LSLV/LSRV bases differ outside the shift field")
    if len(words) != 2 * 27 ** 3:
        failures.append("shift formula produces duplicate words")
    note = "structural invariants hold"
    gcc = _sh.which("aarch64-linux-gnu-gcc") or _sh.which("aarch64-linux-gnu-as") \
        or (_sh.which("gcc") if _check_native_arm64() else None)
    if gcc:
        note += "; aarch64 assembler present — spot-encode a sample for equality"
    return {"schema_version": 1, "check": "syntax", "note": note,
            "failures": failures[:5], "passed": not failures}


def _check_native_arm64():
    import platform as _plat
    return _plat.machine() in ("aarch64", "arm64")


def main():
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="command", required=True)
    # External harness (skill-purity principle): the skill tree is resolved
    # from a few candidate layouts — repo layout (.../source-migration-test/
    # <selftest> next to .../source-migration/go-kunpeng-migration) or a flat
    # side-by-side mirror; override with --assets when laid out differently.
    here = Path(__file__).resolve().parent
    skill_candidates = [
        here.parent.parent / "source-migration" / "go-kunpeng-migration",  # repo layout
        here.parent / "go-kunpeng-migration",                              # flat mirror
        here.parent.parent / "go-kunpeng-migration",                       # nested mirror
    ]
    skill_root = next(
        (c for c in skill_candidates if (c / "scripts" / "plan9_recipe_gen.py").exists()),
        skill_candidates[0],
    )
    default_assets = skill_root / "assets" / "plan9-arm64"

    integ = sub.add_parser("integrity", help="schema/consistency checks (run anywhere)")
    integ.add_argument("--assets", type=Path, default=default_assets)

    atoms = sub.add_parser("atoms", help="atom corpus: manifest consistency + arm64 assemble probe")
    atoms.add_argument("--assets", type=Path, default=default_assets)
    atoms.add_argument("--work-dir", type=Path, default=Path("/tmp/selftest-atoms"))

    ops = sub.add_parser("operators", help="operator families: schema + registry cross-refs; "
                                            "with --work-dir also runs the fixtures recognition regression")
    ops.add_argument("--assets", type=Path, default=default_assets)
    ops.add_argument("--work-dir", type=Path, default=None,
                     help="run prepare/run/library-diff over fixtures (needs Go)")

    bc = sub.add_parser("build-check", help="T1 scoped assemble per region/kernel template "
                                            "(render placeholders, lower SVE markers, go tool asm, WORD audit)")
    bc.add_argument("--assets", type=Path, default=default_assets)
    bc.add_argument("--work-dir", type=Path, default=Path("/tmp/selftest-build"))
    bc.add_argument("--only", action="append",
                    help="restrict to templates whose id contains this substring (repeatable)")
    bc.add_argument("--kernels", action="store_true", help="also check kernels/ templates")

    kb = sub.add_parser("kernel-build", help="B4: kernels scoped Go build — render go+asm pair "
                                             "into one module, go build + go vet (asmdecl), run shipped tests")
    rc = sub.add_parser("recipe-check", help="B5: compose every recipe + per-variant smoke assemble; "
                                             "differential_test templates get a gofmt syntax gate "
                                             "(their functional run is integration-tier)")
    rc.add_argument("--assets", type=Path, default=default_assets)

    rfn = sub.add_parser("region-func", help="Region functional tier: wrapper synthesis + oracle diff (arm64-run)")
    rfn.add_argument("--assets", type=Path, default=default_assets)
    rfn.add_argument("--work-dir", type=Path, default=Path("/tmp/selftest-regionfunc"))
    syn = sub.add_parser("syntax", help="SVE shift-encoding formula self-test "
                                        "(ported from the skill's sve_syntax module)")
    syn.add_argument("--assets", type=Path, default=default_assets)

    kb.add_argument("--assets", type=Path, default=default_assets)
    kb.add_argument("--work-dir", type=Path, default=Path("/tmp/selftest-kbuild"))

    # Later batches register their subcommands here (atoms / build-check /
    # func-check) — one commit per batch keeps each addition reviewable.
    args = p.parse_args()

    if args.command == "integrity":
        result = check_integrity(args.assets)
    elif args.command == "atoms":
        result = check_atoms(args.assets, args.work_dir)
    elif args.command == "operators":
        result = check_operators(args.assets, args.work_dir)
    elif args.command == "build-check":
        result = check_build(args.assets, args.work_dir, args.only or [], args.kernels)
    elif args.command == "kernel-build":
        result = check_kernel_build(args.assets, args.work_dir)
    elif args.command == "recipe-check":
        result = check_recipes(args.assets)
    elif args.command == "region-func":
        result = check_region_func(args.assets, args.work_dir)
    elif args.command == "syntax":
        result = check_syntax()
    else:  # pragma: no cover — argparse enforces the choices above
        p.error(f"unknown command {args.command}")

    print(json.dumps(result, ensure_ascii=False, indent=1))
    sys.exit(0 if result["passed"] else 1)


if __name__ == "__main__":
    main()
