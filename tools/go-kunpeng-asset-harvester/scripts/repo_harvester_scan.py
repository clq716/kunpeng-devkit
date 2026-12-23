#!/usr/bin/env python3
"""Read-only dual-architecture scanner for local Go repositories.

Discovers *_amd64.s, *_arm64.s, pure-Go fallbacks, test files, avo generators,
and upstream C hints, then runs the Skill's built-in scripts/plan9-analysis analyzer public analyze
subcommand on both architectures in a single pass. Never writes inside target repos.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional, Tuple

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))

import batch_queue  # noqa: E402
import target_bridge  # noqa: E402

IGNORE_DIRS = batch_queue.IGNORE_DIRS
BUILD_LINE_RE = re.compile(r"^\s*//(?:\s*\+build\s+|go:build\s+)(.+)$")
FALLBACK_NAME_RE = re.compile(r"(?:generic|noasm|purego|ref|fallback|stub)\.go$", re.IGNORECASE)
AVO_GEN_RE = re.compile(r"//go:generate\b.*(?:asm|avo|gen)", re.IGNORECASE)


def _classify_asm_arch(path: Path) -> List[str]:
    low = path.name.lower()
    if low.endswith("_amd64.s") or "_amd64_" in low:
        return ["amd64"]
    if low.endswith("_arm64.s") or "_arm64_" in low:
        return ["arm64"]
    archs: List[str] = []
    try:
        head = path.read_text(encoding="utf-8", errors="ignore").splitlines()[:25]
    except OSError:
        return archs
    for line in head:
        m = BUILD_LINE_RE.match(line)
        if not m:
            continue
        expr = m.group(1)
        if re.search(r"\bamd64\b", expr) and not re.search(r"!amd64", expr):
            if "amd64" not in archs:
                archs.append("amd64")
        if re.search(r"\barm64\b", expr) and not re.search(r"!arm64", expr):
            if "arm64" not in archs:
                archs.append("arm64")
    return archs


def _scan_repo_files(repo_dir: Path) -> Dict[str, Any]:
    amd64_s: List[str] = []
    arm64_s: List[str] = []
    other_s: List[str] = []
    fallback_go: List[str] = []
    test_go: List[str] = []
    avo_files: List[str] = []
    c_sources: List[str] = []
    packages: Dict[str, Dict[str, List[str]]] = {}

    for root, dirs, files in os.walk(repo_dir):
        dirs[:] = sorted(d for d in dirs if d not in IGNORE_DIRS and not d.startswith("."))
        rel_dir = Path(root).relative_to(repo_dir).as_posix()
        for fn in sorted(files):
            full = Path(root) / fn
            rel = full.relative_to(repo_dir).as_posix()
            pkg = packages.setdefault(
                rel_dir,
                {"amd64_s": [], "arm64_s": [], "go": [], "fallback_go": [], "test_go": []},
            )
            if fn.endswith(".s"):
                archs = _classify_asm_arch(full)
                if "amd64" in archs:
                    amd64_s.append(rel)
                    pkg["amd64_s"].append(rel)
                if "arm64" in archs:
                    arm64_s.append(rel)
                    pkg["arm64_s"].append(rel)
                if not archs:
                    other_s.append(rel)
            elif fn.endswith(".go"):
                if fn.endswith("_test.go"):
                    test_go.append(rel)
                    pkg["test_go"].append(rel)
                else:
                    pkg["go"].append(rel)
                    if FALLBACK_NAME_RE.search(fn):
                        fallback_go.append(rel)
                        pkg["fallback_go"].append(rel)
                    try:
                        head = full.read_text(encoding="utf-8", errors="ignore")[:2048]
                        if AVO_GEN_RE.search(head) or "github.com/mmcloughlin/avo" in head:
                            avo_files.append(rel)
                    except OSError:
                        pass
            elif fn.endswith((".c", ".h")):
                c_sources.append(rel)

    asm_packages = {
        k: v for k, v in packages.items() if v["amd64_s"] or v["arm64_s"]
    }
    if amd64_s and arm64_s:
        mode = "dual-arch-diff"
    elif amd64_s:
        mode = "amd64-gap-mine"
    elif arm64_s:
        mode = "arm64-only"
    else:
        mode = "no-asm"

    return {
        "mode": mode,
        "amd64_s": amd64_s,
        "arm64_s": arm64_s,
        "other_s": other_s,
        "fallback_go": fallback_go,
        "test_go": test_go,
        "avo_files": sorted(set(avo_files)),
        "c_sources": c_sources[:100],
        "asm_packages": asm_packages,
    }


def _select_asm_quota(
    amd64_s: List[str],
    arm64_s: List[str],
    max_asm_files: int,
) -> Tuple[List[str], List[str], int]:
    """Cap total .s files passed to the analyzer while keeping balanced dual-arch coverage."""
    total = len(amd64_s) + len(arm64_s)
    if max_asm_files <= 0 or total <= max_asm_files:
        return list(amd64_s), list(arm64_s), 0
    half = max(1, max_asm_files // 2)
    if amd64_s and arm64_s:
        n_amd = min(len(amd64_s), max(half, max_asm_files - len(arm64_s)))
        n_arm = min(len(arm64_s), max_asm_files - n_amd)
    elif amd64_s:
        n_amd, n_arm = min(len(amd64_s), max_asm_files), 0
    else:
        n_amd, n_arm = 0, min(len(arm64_s), max_asm_files)
    sel_amd = amd64_s[:n_amd]
    sel_arm = arm64_s[:n_arm]
    return sel_amd, sel_arm, total - (len(sel_amd) + len(sel_arm))


def _run_analyzer_analysis(
    target_skill: Path,
    extractor: Path,
    slug: str,
    repo_dir: Path,
    scan_dir: Path,
    amd64_files: List[str],
    arm64_files: List[str],
    module_name: str,
    git_rev: str,
    go_bin: Optional[str],
    timeout_sec: int = 300,
) -> Dict[str, Any]:
    """Analyze AMD64 inputs and peers, or extract a graph for an ARM64-only source."""
    if amd64_files:
        entry = [str(target_bridge.analyzer_cli(target_skill)), "analyze", "--save-cpg"]
    else:
        entry = [str(target_bridge.graph_cli(target_skill))]
    cmd = [
        sys.executable,
        "-B",
        *entry,
        "--project-root",
        str(repo_dir.resolve()),
        "--work-dir",
        str(scan_dir.resolve()),
        "--tag",
        slug,
        "--extractor",
        str(extractor.resolve()),
    ]
    for rel in amd64_files:
        cmd.extend(["--amd64", rel])
    for rel in arm64_files:
        cmd.extend(["--arm64", rel])
    if module_name:
        cmd.extend(["--module", module_name])
    if git_rev:
        cmd.extend(["--revision", git_rev])
    if go_bin:
        cmd.extend(["--project-go", go_bin])

    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, check=False, timeout=max(10, timeout_sec)
        )
    except subprocess.TimeoutExpired:
        return {"status": "timeout", "stderr": f"analyzer analysis timed out after {timeout_sec}s"}
    if proc.returncode != 0:
        try:
            payload = json.loads(proc.stdout) if proc.stdout.strip() else {}
        except ValueError:
            payload = {}
        err = payload.get("error") if isinstance(payload.get("error"), dict) else {}
        return {
            "status": err.get("type") or "error",
            "returncode": proc.returncode,
            "stderr": (err.get("message") if isinstance(err, dict) else None)
            or proc.stderr.strip()[-800:],
            "stdout": proc.stdout.strip()[-400:],
        }
    try:
        return json.loads(proc.stdout)
    except ValueError:
        return {"status": "error", "stderr": f"Invalid JSON from analyzer: {proc.stdout[-400:]}"}


def scan_one_repo(
    repo_entry: Dict[str, Any],
    work_dir: Path,
    target_skill: Path,
    extractor: Optional[Path],
    go_bin: Optional[str],
    per_repo_timeout: int = 300,
    max_asm_files: int = 250,
) -> Tuple[str, str, Optional[str], Dict[str, Any]]:
    slug = repo_entry["slug"]
    mode = "unknown"
    try:
        repo_dir = Path(repo_entry["path"]).resolve()
        scan_dir = (work_dir / "scans" / slug).resolve()
        scan_dir.mkdir(parents=True, exist_ok=True)

        if not repo_dir.is_dir():
            return slug, "failed", f"Repository directory missing: {repo_dir}", {"mode": mode}

        inv = _scan_repo_files(repo_dir)
        mode = inv["mode"]

        upstream_hints: Dict[str, Any] = {}
        sniffer = target_bridge.import_upstream_c_sniff(target_skill)
        if sniffer and hasattr(sniffer, "sniff_asm_upstream_c"):
            for rel in (inv["amd64_s"] + inv["arm64_s"])[:40]:
                try:
                    hint = sniffer.sniff_asm_upstream_c(repo_dir / rel, repo_dir)
                    if hint:
                        upstream_hints[rel] = hint
                except Exception:
                    continue

        sel_amd64, sel_arm64, truncated_cnt = _select_asm_quota(
            inv["amd64_s"], inv["arm64_s"], max_asm_files=max_asm_files
        )

        cfg_result: Dict[str, Any] = {"status": "not_applicable"}
        if mode != "no-asm":
            if extractor is None:
                return slug, "failed", "analyzer extractor unavailable (check go toolchain)", {"mode": mode}
            cfg_result = _run_analyzer_analysis(
                target_skill=target_skill,
                extractor=extractor,
                slug=slug,
                repo_dir=repo_dir,
                scan_dir=scan_dir,
                amd64_files=sel_amd64,
                arm64_files=sel_arm64,
                module_name=repo_entry.get("go_module", ""),
                git_rev=repo_entry.get("git_rev", ""),
                go_bin=go_bin,
                timeout_sec=per_repo_timeout,
            )

        summary = {
            "schema_version": 1,
            "slug": slug,
            "name": repo_entry.get("name", repo_dir.name),
            "path": str(repo_dir),
            "go_module": repo_entry.get("go_module", ""),
            "git_rev": repo_entry.get("git_rev", ""),
            "mode": mode,
            "asm_files_truncated": truncated_cnt > 0,
            "truncated_asm_files": truncated_cnt,
            "inventory": inv,
            "upstream_c_hints": upstream_hints,
            "plan9_cfg": cfg_result,
        }
        (scan_dir / "scan_summary.json").write_text(
            json.dumps(summary, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )

        if mode == "no-asm":
            return slug, "skipped", None, {"mode": mode, "asm_functions": 0}
        if cfg_result.get("status") not in ("complete", "partial"):
            return slug, "failed", cfg_result.get("stderr") or f"analyzer status={cfg_result.get('status')}", {"mode": mode}
        return (
            slug,
            "scanned",
            None,
            {
                "mode": mode,
                "asm_functions": cfg_result.get("function_count", cfg_result.get("functions", 0)),
                "asm_files_truncated": truncated_cnt > 0,
                "truncated_asm_files": truncated_cnt,
                "cpg_path": cfg_result.get("cpg"),
            },
        )
    except Exception as exc:
        return slug, "failed", str(exc)[:600], {"mode": mode}


def main() -> int:
    parser = argparse.ArgumentParser(description="Scan local Go repositories for dual-arch Plan 9 assets.")
    parser.add_argument("--work-dir", type=Path, required=True)
    parser.add_argument("--target-skill", type=Path, help="Path to go-kunpeng-migration root")
    parser.add_argument("--slug", help="Optional: scan only a single repo slug from batch_manifest.json")
    parser.add_argument("--resume", action="store_true", help="Skip repos already scanned/merged/skipped")
    parser.add_argument("--workers", type=int, default=4, help="Concurrent repo scan workers")
    parser.add_argument("--per-repo-timeout", type=int, default=300, help="Seconds allowed per repo analyzer analysis")
    parser.add_argument("--max-asm-files", type=int, default=250, help="Cap total .s files analyzed per repo")
    parser.add_argument("--deadline-epoch", type=float, help="Optional Unix epoch stop deadline for new submissions")
    parser.add_argument("--go-bin", help="Explicit Go executable path")
    args = parser.parse_args()

    try:
        work_dir = args.work_dir.resolve()
        target_skill = target_bridge.resolve_target_skill(args.target_skill)
        go_bin = target_bridge.find_go_binary(args.go_bin)
        doc = batch_queue.load_manifest(work_dir)
        targets = doc["repos"]
        if args.slug:
            targets = [r for r in targets if r["slug"] == args.slug]
            if not targets:
                raise KeyError(f"Slug not found in manifest: {args.slug}")
        elif args.resume:
            targets = [r for r in targets if r.get("status") == "pending"]

        need_extractor = any(
            (r.get("quick_stats") or {}).get("asm_files", 0) > 0 for r in targets
        )
        extractor: Optional[Path] = None
        if need_extractor and targets:
            extractor, prep_info = target_bridge.ensure_plan9_extractor(
                target_skill=target_skill,
                work_dir=work_dir,
                project_root=Path(targets[0]["path"]).resolve(),
                go_bin=go_bin,
            )
            if extractor is None:
                raise RuntimeError(f"Failed to prepare analyzer extractor: {prep_info}")

        results: List[Dict[str, Any]] = []
        stopped_by_deadline = False
        with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
            fut_to_slug: Dict[Any, str] = {}
            for r in targets:
                if args.deadline_epoch is not None and time.time() >= args.deadline_epoch:
                    stopped_by_deadline = True
                    break
                fut = pool.submit(
                    scan_one_repo,
                    r,
                    work_dir,
                    target_skill,
                    extractor,
                    go_bin,
                    args.per_repo_timeout,
                    args.max_asm_files,
                )
                fut_to_slug[fut] = r["slug"]

            for fut in as_completed(fut_to_slug):
                fallback_slug = fut_to_slug[fut]
                try:
                    slug, status, err, extra = fut.result()
                except Exception as exc:
                    slug, status, err, extra = fallback_slug, "failed", str(exc)[:600], {}
                batch_queue.update_repo_status(
                    work_dir, slug, status, mode=extra.get("mode"), error=err, extra=extra
                )
                results.append({"slug": slug, "status": status, "error": err, **extra})

        latest = batch_queue.load_manifest(work_dir)
        print(
            json.dumps(
                {
                    "ok": True,
                    "processed": len(results),
                    "stopped_by_deadline": stopped_by_deadline,
                    "status_counts": batch_queue.status_counts(latest),
                    "results": results,
                },
                indent=2,
                ensure_ascii=False,
            )
        )
        return 0
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
