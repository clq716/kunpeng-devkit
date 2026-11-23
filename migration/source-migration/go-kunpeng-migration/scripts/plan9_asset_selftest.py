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


def main():
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="command", required=True)
    default_assets = Path(__file__).resolve().parent.parent / "assets" / "plan9-arm64"

    integ = sub.add_parser("integrity", help="schema/consistency checks (run anywhere)")
    integ.add_argument("--assets", type=Path, default=default_assets)

    # Later batches register their subcommands here (atoms / build-check /
    # func-check) — one commit per batch keeps each addition reviewable.
    args = p.parse_args()

    if args.command == "integrity":
        result = check_integrity(args.assets)
    else:  # pragma: no cover — argparse enforces the choices above
        p.error(f"unknown command {args.command}")

    print(json.dumps(result, ensure_ascii=False, indent=1))
    sys.exit(0 if result["passed"] else 1)


if __name__ == "__main__":
    main()
