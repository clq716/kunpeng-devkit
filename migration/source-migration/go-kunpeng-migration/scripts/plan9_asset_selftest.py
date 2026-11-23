#!/usr/bin/env python3
"""Asset self-test campaign driver (z5).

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

    # 4. Soft: source_sha256 drift — the recorded hash pins the template
    # body the evidence was earned on (evidence-archive: any later edit
    # downgrades the evidence to historical). Report stale entries; B4
    # re-verifies them on the ARM64 host before re-pinning or downgrading.
    stale_fv = []
    for label, doc, files_of in (
        ("region", regions_doc, lambda t: {"asm": t["file"]}),
        ("kernel", kernels_doc, lambda t: t.get("files") or {}),
    ):
        for t in doc["templates"]:
            hashes = (t.get("validation") or {}).get("source_sha256") or {}
            if not hashes or t.get("validation", {}).get("status") != "functionally-validated":
                continue
            for name, rel in files_of(t).items():
                if name not in hashes or not isinstance(rel, str) or "/" in rel and not (opt / rel).exists():
                    if name not in hashes:
                        stale_fv.append({"kind": label, "id": t["id"], "file": rel,
                                         "reason": "no recorded hash"})
                    continue
                target = (opt / rel) if "/" in rel else (opt / "regions" / rel)
                if target.exists() and _sha256(target) != hashes[name]:
                    stale_fv.append({"kind": label, "id": t["id"], "file": rel,
                                     "reason": "template body changed since evidence"})

    status = {t.get("validation", {}).get("status", "<none>"): 0 for t in regions_doc["templates"]}
    for t in regions_doc["templates"]:
        status[t.get("validation", {}).get("status", "<none>")] += 1
    kstatus = {}
    for t in kernels_doc["templates"]:
        kstatus[t.get("validation", {}).get("status", "<none>")] = kstatus.get(
            t.get("validation", {}).get("status", "<none>"), 0) + 1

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
            for alt in re.split(r"\s+or\s+| 或 |/|、", part):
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

    scripts = Path(__file__).resolve().parent
    failures = []
    consistency = None
    try:
        r = _sp.run([_sys.executable, "-B", str(scripts / "plan9_atoms.py"),
                     "export", "--check", "--output", str(assets / "atoms" / "atoms.json")],
                    capture_output=True, text=True, timeout=120)
        try:
            consistency = json.loads(r.stdout)
        except ValueError:
            consistency = {"status": "unparsed", "stdout": r.stdout[:200],
                           "stderr": r.stderr[:200]}
        if r.returncode != 0 or consistency.get("status") != "current":
            failures.append({"check": "atoms-manifest", "detail": consistency})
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
    return {
        "schema_version": 1,
        "check": "atoms",
        "corpus_rows": len(rows),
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

    scripts = Path(__file__).resolve().parent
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
        fixtures = sorted(str(p.relative_to(assets / "fixtures"))
                          for p in (assets / "fixtures").rglob("*.s"))
        argv = [ _sys.executable, "-B", str(scripts / "plan9-cfg" / "run.py"),
                 "--extractor", str(work_dir / "build" / "plan9-cfg" / "plan9-cfg"),
                 "--project-root", str(assets / "fixtures"), "--work-dir", str(work_dir),
                 "--amd64-level", "3"]
        for rel in fixtures:
            argv += ["--amd64", rel]
        r = _sp.run(argv, capture_output=True, text=True, timeout=1800)
        if r.returncode != 0:
            result["recognition"] = {"status": "extract-failed",
                                     "stderr": r.stderr.strip()[-400:]}
            result["passed"] = False
            return result
        d = _sp.run([_sys.executable, "-B", str(scripts / "plan9_pipeline.py"),
                     "library-diff", "--cpg", str(work_dir / "cpg" / "cpg.json")],
                    capture_output=True, text=True, timeout=600)
        try:
            diff = json.loads(d.stdout)
        except ValueError:
            result["recognition"] = {"status": "diff-unparsed", "stdout": d.stdout[:300]}
            result["passed"] = False
            return result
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


def main():
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="command", required=True)
    default_assets = Path(__file__).resolve().parent.parent / "assets" / "plan9-arm64"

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

    # Later batches register their subcommands here (atoms / build-check /
    # func-check) — one commit per batch keeps each addition reviewable.
    args = p.parse_args()

    if args.command == "integrity":
        result = check_integrity(args.assets)
    elif args.command == "atoms":
        result = check_atoms(args.assets, args.work_dir)
    elif args.command == "operators":
        result = check_operators(args.assets, args.work_dir)
    else:  # pragma: no cover — argparse enforces the choices above
        p.error(f"unknown command {args.command}")

    print(json.dumps(result, ensure_ascii=False, indent=1))
    sys.exit(0 if result["passed"] else 1)


if __name__ == "__main__":
    main()
