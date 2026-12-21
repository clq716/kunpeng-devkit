#!/usr/bin/env python3
"""AMD64 Plan 9 静态分析独立 CLI 入口。

零模型调用、零 Skill 运行时依赖；默认运行 L0-L3 分析与残差归因，
可通过 `--target-assets` 或 `PLAN9_TARGET_ASSETS` 启用可选 L4 目标映射匹配。
"""

import argparse
import concurrent.futures
import csv
import gc
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List, NamedTuple, Optional, Tuple

_TOOL_ROOT = Path(__file__).resolve().parent
_SRC_DIR = _TOOL_ROOT / "src"
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

from analyzer_common import ANALYSIS_ASSETS_DIR, TOOL_ROOT, ensure_import_paths  # noqa: E402

ensure_import_paths()

import analysis_report  # noqa: E402
import analyze as cfg_analyze  # noqa: E402
import asset_audit  # noqa: E402
import asset_gaps  # noqa: E402
import asset_registry  # noqa: E402
import brief  # noqa: E402
import plan9_asset_graph  # noqa: E402
import prepare as cfg_prepare  # noqa: E402
import render as cfg_render  # noqa: E402
import run as cfg_run  # noqa: E402

SCHEMA_VERSION = 1
_SKIP_SCAN_DIRS = {".git", "vendor", "node_modules", ".idea", ".vscode"}


def _emit_json(payload: Any, *, indent: Optional[int] = 2) -> None:
    kwargs: Dict[str, Any] = {"ensure_ascii": False}
    if indent is None:
        kwargs["separators"] = (",", ":")
    else:
        kwargs["indent"] = indent
    sys.stdout.write(json.dumps(payload, **kwargs) + "\n")


def _detect_go_version(build_go: Optional[str] = None) -> Optional[str]:
    exe = build_go or shutil.which("go")
    if not exe:
        return None
    try:
        proc = subprocess.run(
            [str(exe), "version"],
            check=False,
            capture_output=True,
            text=True,
            timeout=15,
            env={**os.environ, "GOTOOLCHAIN": "local", "GOWORK": "off"},
        )
        return proc.stdout.strip() or None if proc.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        return None


def _count_analysis_assets() -> Dict[str, int]:
    counts: Dict[str, int] = {}
    for category in ("architecture", "instructions", "behaviors", "patterns", "recognition", "maintenance"):
        folder = ANALYSIS_ASSETS_DIR / category
        counts[category] = len(list(folder.glob("*.json"))) if folder.is_dir() else 0
    return counts


def _cmd_version(args: argparse.Namespace) -> int:
    target = asset_registry.resolve_target_assets(args.target_assets)
    counts = _count_analysis_assets()
    payload: Dict[str, Any] = {
        "tool": "plan9-analyzer",
        "schema_version": SCHEMA_VERSION,
        "tool_root": str(TOOL_ROOT),
        "assets_dir": str(ANALYSIS_ASSETS_DIR),
        "analysis_asset_counts": counts,
        "analysis_assets_total": sum(counts.values()),
        "target_assets": str(target) if target else None,
        "mode": "L0-L4" if target else "L0-L3",
        "assets_sha256": analysis_report.assets_digest(target),
        "python": platform.python_version(),
        "go": _detect_go_version(args.build_go),
    }
    _emit_json(payload)
    return 0


def _cmd_prepare(args: argparse.Namespace) -> int:
    try:
        result = cfg_prepare.prepare(
            args.project_root.resolve(),
            args.work_dir.resolve(),
            args.build_go,
            args.goproxy,
            args.gosumdb,
            force=args.force,
        )
    except (OSError, ValueError, KeyError, RuntimeError) as exc:
        _emit_json({"status": "unavailable", "binary": None, "message": str(exc)})
        return 1
    _emit_json(result)
    return 0


def _cmd_for_plan(args: argparse.Namespace) -> int:
    """按包发布可重放的 CPG、摘要与证据到 `<work-dir>/analysis/<tag>`，不渲染 CFG。"""
    try:
        project = cfg_run.absolute_directory(args.project_root.absolute(), "--project-root", True)
        work = cfg_run.absolute_directory(args.work_dir.absolute(), "--work-dir", False)
        if args.extractor is not None:
            extractor = args.extractor.absolute()
        else:
            built = cfg_prepare.prepare(project, work, args.build_go, args.goproxy, args.gosumdb)
            extractor = Path(built["binary"])
        result = cfg_run.run(argparse.Namespace(
            project_root=project,
            work_dir=work,
            extractor=extractor,
            amd64=list(args.amd64 or []),
            arm64=list(args.arm64 or []),
            package_dir=args.package_dir,
            layout_dir=list(args.layout_dir or []),
            module=args.module,
            revision=args.revision,
            go_version=args.go_version,
            project_go=args.project_go,
            tags=args.tags,
            amd64_level=args.amd64_level,
            cgo=args.cgo,
            baseline_tag=args.baseline_tag,
            for_plan=True,
            tag=args.tag,
            target_assets=asset_registry.resolve_target_assets(args.target_assets),
        ))
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RuntimeError,
            subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        _emit_json({"status": "error", "message": str(exc)})
        return 1
    _emit_json(dict(result, extractor=str(extractor)))
    return 0


def _cmd_classify(args: argparse.Namespace) -> int:
    project = args.project_root.resolve()
    work = args.work_dir.resolve()
    try:
        if not project.is_dir():
            raise cfg_prepare.PreparationError(f"project root is not a directory: {project}")
        files = (
            [str(f) for f in args.file]
            if args.file
            else [p.as_posix() if isinstance(p, Path) else str(p) for p in cfg_analyze._list_asm_candidates(project)]
        )
        if not files:
            _emit_json({
                "verdicts": {},
                "reasons": {},
                "active": {},
                "context": {
                    "go_bin": args.build_go or "",
                    "go_version": args.go_version or "",
                    "tags": args.tags,
                    "amd64_level": args.amd64_level,
                    "cgo": args.cgo,
                },
            })
            return 0
        built = cfg_prepare.prepare(project, work, args.build_go, args.goproxy, args.gosumdb)
        effective_go_version = args.go_version or built.get("go_version") or ""
        result = cfg_prepare.classify_constraints(
            project,
            work,
            args.build_go or built.get("go_launcher"),
            files,
            tags=args.tags,
            go_version=effective_go_version,
            amd64_level=args.amd64_level,
            cgo=args.cgo,
            extractor=Path(built["binary"]),
        )
    except (OSError, ValueError, KeyError, RuntimeError) as exc:
        _emit_json({"status": "error", "message": str(exc)})
        return 1
    _emit_json(result)
    return 0


def _run_single_analysis(args: argparse.Namespace) -> Tuple[int, Dict[str, Any]]:
    if not args.project_root and not args.cpg:
        raise ValueError("provide --project-root or --cpg")
    if args.cpg and args.amd64:
        raise ValueError("--amd64 selects source files; cannot combine it with --cpg")

    out_dir = args.out_dir.resolve() if args.out_dir else None
    if args.work_dir is not None:
        work = cfg_run.absolute_directory(args.work_dir.absolute(), "--work-dir", False)
    elif out_dir is not None:
        work = cfg_run.absolute_directory((out_dir.parent / f".plan9-work-{out_dir.name}").absolute(), "--work-dir", False)
    elif args.cpg and args.summary_only:
        work = None
    else:
        raise ValueError("provide --work-dir or --out-dir")

    project = None
    if args.project_root:
        project = cfg_run.absolute_directory(args.project_root.absolute(), "--project-root", True)
        if work is not None and work.is_relative_to(project):
            raise ValueError("work directory must be outside the project")
        if out_dir is not None and (out_dir.is_relative_to(project) or cfg_prepare.overlaps(project, out_dir)):
            raise ValueError("analysis output must be outside the project")

    target_assets = asset_registry.resolve_target_assets(args.target_assets)
    ns = argparse.Namespace(
        project_root=project,
        amd64=list(args.amd64 or []),
        cpg=args.cpg.resolve() if args.cpg else None,
        work_dir=work,
        function=args.function,
        tag=args.tag,
        summary_only=args.summary_only,
        build_go=args.build_go,
        go_version=args.go_version,
        tags=args.tags,
        amd64_level=args.amd64_level,
        cgo=args.cgo,
        baseline_tag=args.baseline_tag,
        target_assets=target_assets,
        arm64=[],
        module=None,
        revision=None,
    )

    dest = None
    if not args.summary_only:
        tag = cfg_run._validate_tag(args.tag)
        dest = out_dir if out_dir is not None else (work / "analysis" / (tag or ""))
        cfg_run.reject_symlinks(dest)
        if project and cfg_prepare.overlaps(project, dest):
            raise ValueError("analysis output must be outside the project")

    graph = cfg_analyze._read_cpg(ns) if ns.cpg else cfg_analyze._extract(ns)
    active = [fn for fn in graph["functions"] if fn["goarch"] == "amd64" and fn["build_active"]]
    if not active:
        diagnostics = graph.get("diagnostics", []) + graph.get("host_diagnostics", [])
        constraint_diagnostics = getattr(ns, "constraint_unresolved", [])
        problems = diagnostics or constraint_diagnostics
        raise brief.QueryError(
            "unsupported" if problems else "no-active",
            f"no active amd64 function; check tags and inputs: {problems[:4]}",
            diagnostics=diagnostics,
            inactive_diagnostics=graph.get("inactive_diagnostics", []),
            next="check build constraints and extraction diagnostics",
            **({"constraint_diagnostics": constraint_diagnostics} if constraint_diagnostics else {}),
        )
    if args.function:
        selected = brief._resolve_function({"functions": active}, args.function)
        graph["functions"] = [selected]
    del active

    mode = "L0-L4" if target_assets else "L0-L3"
    if args.summary_only:
        report = analysis_report.Report(None, graph, per_function=True, target_assets=target_assets)
        result = brief.build_briefs(
            graph,
            project,
            report=report,
            consume=True,
            summary_only=True,
            target_assets=target_assets,
        )
        result["mode"] = mode
        result["target_assets"] = str(target_assets) if target_assets else None
    else:
        _, index = analysis_report.export(
            graph,
            project,
            dest,
            brief.build_briefs,
            brief.render_markdown,
            consume=True,
            save_cpg=args.save_cpg,
            target_assets=target_assets,
        )
        result = {
            "status": index["status"],
            "mode": mode,
            "target_assets": str(target_assets) if target_assets else None,
            "function_count": index["function_count"],
            "analysis_dir": str(dest),
            "index": str(dest / "index.json"),
            "briefs": str(dest / "briefs.md"),
            "briefs_json": str(dest / "briefs.json"),
        }
        if args.save_cpg:
            result["cpg"] = str(dest / "cpg.json")

    unresolved = getattr(ns, "constraint_unresolved", None) or []
    if unresolved:
        result["constraint_diagnostics"] = unresolved
    context = getattr(ns, "constraint_context", None) or {}
    if context:
        result["constraint_context"] = context
    return 0, result


def _cmd_analyze(args: argparse.Namespace) -> int:
    thresholds = gc.get_threshold()
    adjusted = gc.isenabled() and 0 < thresholds[0] < 10_000
    try:
        if adjusted:
            gc.set_threshold(10_000, *thresholds[1:])
        code, result = _run_single_analysis(args)
    except brief.QueryError as exc:
        result = exc.document()
        code = 1
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        result = {"error": {"type": type(exc).__name__, "message": str(exc)}}
        code = 1
    finally:
        if adjusted:
            gc.set_threshold(*thresholds)
    _emit_json(result)
    return code


class _BatchTarget(NamedTuple):
    project_id: str
    label: str
    path: Path


def _has_asm_sources(repo_dir: Path) -> bool:
    return next(cfg_analyze._iter_asm_candidates(repo_dir), None) is not None


def _has_repo_marker(directory: Path) -> bool:
    with os.scandir(directory) as it:
        for entry in it:
            name = entry.name
            if name == ".git":
                return True
            if name == "go.mod" and entry.is_file():
                return True
            if name.endswith((".go", ".s")) and entry.is_file():
                return True
    return False


def _sanitize_project_id(label: str) -> str:
    parts = [p for p in re.split(r"[/\\]+", label.strip()) if p and p not in (".", "..")]
    cleaned: List[str] = []
    for part in parts:
        seg = re.sub(r"[^A-Za-z0-9._-]+", "_", part).strip("._")
        cleaned.append(seg or "repo")
    return "__".join(cleaned) or "repo"


def _disambiguate_project_id(base_id: str, path: Path, used: set) -> str:
    digest = hashlib.sha256(str(path).encode("utf-8")).hexdigest()
    width = 8
    pid = f"{base_id}__{digest[:width]}"
    while pid in used:
        width += 2
        if width > len(digest):
            pid = f"{base_id}__{digest}__{len(used)}"
            break
        pid = f"{base_id}__{digest[:width]}"
    return pid


def _assign_project_ids(entries: List[Tuple[str, Path]]) -> List[_BatchTarget]:
    raw_ids = [_sanitize_project_id(label) for label, _ in entries]
    counts = Counter(raw_ids)
    used: set = set()
    targets: List[_BatchTarget] = []
    for (label, path), base_id in zip(entries, raw_ids):
        pid = base_id
        if counts[base_id] > 1 or pid in used:
            pid = _disambiguate_project_id(base_id, path, used)
        used.add(pid)
        targets.append(_BatchTarget(project_id=pid, label=label, path=path))
    return targets


def _scan_corpus_entries(corpus_root: Path) -> List[Tuple[str, Path]]:
    entries: List[Tuple[str, Path]] = []
    top_dirs = sorted(
        entry for entry in corpus_root.iterdir()
        if entry.is_dir() and not entry.name.startswith(".") and not entry.is_symlink()
    )
    for entry in top_dirs:
        if _has_repo_marker(entry):
            entries.append((entry.name, entry.resolve()))
            continue
        children = sorted(
            child for child in entry.iterdir()
            if (
                child.is_dir()
                and not child.name.startswith(".")
                and not child.is_symlink()
                and child.name not in _SKIP_SCAN_DIRS
            )
        )
        if any(_has_repo_marker(child) for child in children):
            for child in children:
                if _has_repo_marker(child) or _has_asm_sources(child):
                    entries.append((f"{entry.name}/{child.name}", child.resolve()))
        else:
            entries.append((entry.name, entry.resolve()))
    return entries


def _load_project_list(project_list: Path, corpus_root: Optional[Path]) -> List[Tuple[str, Path]]:
    entries: List[Tuple[str, Path]] = []
    seen_paths: set = set()
    for line in project_list.read_text(encoding="utf-8").splitlines():
        item = line.strip()
        if not item or item.startswith("#"):
            continue
        raw_path = Path(item)
        if raw_path.is_absolute():
            repo = raw_path.resolve()
        elif corpus_root is not None:
            repo = (corpus_root / raw_path).resolve()
        else:
            raise ValueError(f"relative entry in --project-list requires --corpus-root: {item}")
        if not repo.is_dir():
            raise FileNotFoundError(f"project directory from --project-list not found: {repo}")
        if repo in seen_paths:
            continue
        seen_paths.add(repo)
        if corpus_root is not None and repo.is_relative_to(corpus_root):
            label = repo.relative_to(corpus_root).as_posix()
        elif repo.parent != repo and repo.parent.name:
            label = f"{repo.parent.name}/{repo.name}"
        else:
            label = repo.name
        entries.append((label, repo))
    return entries


def _discover_batch_targets(
    corpus_root: Optional[Path],
    project_list: Optional[Path],
    requested: List[str],
) -> List[_BatchTarget]:
    if project_list is not None:
        raw_entries = _load_project_list(project_list, corpus_root)
        allow_fallback = False
    elif corpus_root is not None:
        raw_entries = _scan_corpus_entries(corpus_root)
        allow_fallback = True
    else:
        raise ValueError("provide --corpus-root or --project-list")

    deduped: List[Tuple[str, Path]] = []
    seen_paths: set = set()
    for label, path in raw_entries:
        if path in seen_paths:
            continue
        seen_paths.add(path)
        deduped.append((label, path))

    candidates = _assign_project_ids(deduped)
    if not requested:
        return candidates

    selected: List[_BatchTarget] = []
    selected_paths: set = set()
    used_ids = {t.project_id for t in candidates}
    for raw in requested:
        for item in raw.split(","):
            token = item.strip()
            if not token:
                continue
            clean = token.rstrip("/\\") or token
            exact = [t for t in candidates if clean == t.label or clean == t.project_id]
            matches = exact if exact else [t for t in candidates if t.path.name == clean]
            if len(matches) > 1:
                names = ", ".join(m.label for m in matches[:5])
                raise ValueError(f"ambiguous project selector '{token}': matches {names}")
            if len(matches) == 1:
                target = matches[0]
            elif allow_fallback and corpus_root is not None:
                candidate = (corpus_root / clean).resolve()
                if not candidate.is_dir():
                    raise FileNotFoundError(f"requested corpus project not found: {candidate}")
                label = (
                    candidate.relative_to(corpus_root).as_posix()
                    if candidate.is_relative_to(corpus_root)
                    else clean
                )
                target = _assign_project_ids([(label, candidate)])[0]
                if target.project_id in used_ids:
                    pid = _disambiguate_project_id(target.project_id, candidate, used_ids)
                    target = _BatchTarget(project_id=pid, label=label, path=candidate)
                used_ids.add(target.project_id)
            else:
                raise FileNotFoundError(f"requested corpus project not found: {token}")
            if target.path not in selected_paths:
                selected_paths.add(target.path)
                selected.append(target)
    return selected


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _read_jsonl(path: Path) -> List[Dict[str, Any]]:
    if not path.is_file():
        return []
    rows: List[Dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                rows.append(json.loads(line))
    return rows


def _classify_residual_cluster(item: Dict[str, Any]) -> str:
    op = str(item.get("opcode") or item.get("op") or "").strip()
    kind = str(item.get("kind") or item.get("reason") or item.get("category") or item.get("stage") or "").strip()
    if kind and op:
        return f"{kind}:{op}"
    if kind:
        return kind
    if op:
        return f"op:{op}"
    keys = ",".join(sorted(item.keys()))
    return f"keys:{keys}" if keys else "unknown-residual"


def _analyze_corpus_repo(
    target: _BatchTarget,
    *,
    has_asm: bool,
    analysis_root: Path,
    work_dir: Path,
    args: argparse.Namespace,
    target_assets: Optional[Path],
) -> Dict[str, Any]:
    name = target.project_id
    repo = target.path
    if not has_asm:
        return {
            "project": name,
            "path": str(repo),
            "status": "skipped",
            "function_count": 0,
            "reachable_ops": 0,
            "gap_count": 0,
            "bound_ops": 0,
            "direct_gaps": 0,
            "propagated_gaps": 0,
            "unknown_relations": 0,
            "duration_sec": 0.0,
            "error": "no_asm_files",
            "analysis_dir": None,
        }

    dest = analysis_root / name
    cmd = [
        sys.executable,
        "-B",
        str(Path(__file__).resolve()),
        "analyze",
        "--project-root", str(repo),
        "--work-dir", str(work_dir),
        "--out-dir", str(dest),
        "--tags", args.tags,
        "--amd64-level", str(args.amd64_level),
        "--baseline-tag", args.baseline_tag,
    ]
    if args.build_go:
        cmd.extend(["--build-go", args.build_go])
    if args.go_version:
        cmd.extend(["--go-version", args.go_version])
    if args.cgo:
        cmd.append("--cgo")
    if target_assets is not None:
        cmd.extend(["--target-assets", str(target_assets)])
    if args.save_cpg:
        cmd.append("--save-cpg")

    started = time.monotonic()
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=args.timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return {
            "project": name,
            "path": str(repo),
            "status": "error",
            "function_count": 0,
            "reachable_ops": 0,
            "gap_count": 0,
            "bound_ops": 0,
            "direct_gaps": 0,
            "propagated_gaps": 0,
            "unknown_relations": 0,
            "duration_sec": round(time.monotonic() - started, 3),
            "error": f"timeout after {args.timeout}s",
            "analysis_dir": str(dest) if dest.exists() else None,
        }
    elapsed = round(time.monotonic() - started, 3)

    payload: Dict[str, Any] = {}
    if proc.stdout.strip():
        try:
            payload = json.loads(proc.stdout)
        except ValueError:
            payload = {}

    if proc.returncode != 0:
        err_obj = payload.get("error") if isinstance(payload.get("error"), dict) else {}
        status = err_obj.get("type") or err_obj.get("status") or "error"
        if status not in ("unsupported", "no-active"):
            status = "error"
        message = err_obj.get("message") or proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
        return {
            "project": name,
            "path": str(repo),
            "status": status,
            "function_count": 0,
            "reachable_ops": 0,
            "gap_count": 0,
            "bound_ops": 0,
            "direct_gaps": 0,
            "propagated_gaps": 0,
            "unknown_relations": 0,
            "duration_sec": elapsed,
            "error": message[:400],
            "analysis_dir": str(dest) if dest.exists() else None,
        }

    index_path = dest / "index.json"
    index = _read_json(index_path)
    return {
        "project": name,
        "path": str(repo),
        "status": index.get("status", "complete"),
        "function_count": int(index.get("function_count", 0)),
        "reachable_ops": 0,
        "gap_count": 0,
        "bound_ops": 0,
        "direct_gaps": 0,
        "propagated_gaps": 0,
        "unknown_relations": 0,
        "duration_sec": elapsed,
        "error": "",
        "analysis_dir": str(dest),
    }


def _aggregate_project_metrics(
    entry: Dict[str, Any],
    *,
    opcode_gaps: Counter,
    opcode_functions: Dict[str, set],
    opcode_projects: Dict[str, set],
    propagated_roots: Counter,
    root_projects: Dict[str, set],
    gap_reasons: Counter,
    residual_clusters: Counter,
    residual_samples: Dict[str, Any],
    audit: Optional[Any],
) -> None:
    if not entry.get("analysis_dir"):
        return
    analysis_dir = Path(entry["analysis_dir"])
    index_path = analysis_dir / "index.json"
    if not index_path.is_file():
        return
    index = _read_json(index_path)
    project_name = entry["project"]
    if audit is not None:
        audit.project(project_name, index.get("status", "complete"), index)

    for fn_item in index.get("functions", []):
        fn_dir = analysis_dir / fn_item["directory"]
        fn_id = fn_item.get("function_id", fn_item["directory"])
        if audit is not None:
            audit.inspect(project_name, fn_dir, fn_item)

        cov = fn_item.get("coverage") or {}
        entry["reachable_ops"] += int(cov.get("reachable", 0))
        entry["bound_ops"] += int(cov.get("bound", 0))
        entry["gap_count"] += int(fn_item.get("gaps", 0))
        entry["unknown_relations"] += int(fn_item.get("relation_unknown", 0))

        ops_by_id = {row["id"]: row for row in _read_jsonl(fn_dir / "semantics.jsonl")}
        edges = _read_jsonl(fn_dir / "dataflow.jsonl")
        gaps = _read_json(fn_dir / "gaps.json") if (fn_dir / "gaps.json").is_file() else []
        origins = asset_gaps.propagated_origins(ops_by_id, edges) if gaps else {}

        for gap in gaps:
            reason = str(gap.get("reason") or "unknown").partition(":")[0]
            gap_reasons[reason] += 1
            oid = gap.get("operation")
            op = ops_by_id.get(oid, {}) if oid else {}
            if reason == "unmodelled-instruction-effects" and op.get("opcode"):
                entry["direct_gaps"] += 1
                code = op["opcode"]
                opcode_gaps[code] += 1
                opcode_functions.setdefault(code, set()).add((project_name, fn_id))
                opcode_projects.setdefault(code, set()).add(project_name)
            elif reason == "depends-on-unknown-value":
                entry["propagated_gaps"] += 1

        for sources in origins.values():
            if isinstance(sources, list) and sources:
                root_op = ops_by_id.get(sources[0], {})
                root_code = (
                    "undefined-flag"
                    if root_op.get("gaps") == ["depends-on-unknown-value"]
                    else str(root_op.get("opcode") or "unknown")
                )
            else:
                root_code = str(sources)
            propagated_roots[root_code] += 1
            root_projects.setdefault(root_code, set()).add(project_name)

        residuals_path = fn_dir / "residuals.json"
        if residuals_path.is_file():
            for res in _read_json(residuals_path):
                if isinstance(res, dict):
                    cluster = _classify_residual_cluster(res)
                    residual_clusters[cluster] += 1
                    residual_samples.setdefault(cluster, {"project": project_name, "function": fn_id, "item": res})


def _cmd_batch(args: argparse.Namespace) -> int:
    corpus_root = args.corpus_root.resolve() if args.corpus_root is not None else None
    project_list = args.project_list.resolve() if args.project_list is not None else None
    if corpus_root is None and project_list is None:
        _emit_json({"error": {"type": "ValueError", "message": "provide --corpus-root or --project-list"}})
        return 1

    out_dir = args.out_dir.resolve()
    work_dir = args.work_dir.resolve() if args.work_dir else (out_dir / "_work")
    if corpus_root is not None:
        if not corpus_root.is_dir():
            _emit_json({"error": {"type": "NotFound", "message": f"corpus root does not exist: {corpus_root}"}})
            return 1
        if out_dir.is_relative_to(corpus_root):
            _emit_json({"error": {"type": "ValueError", "message": "--out-dir must be outside --corpus-root"}})
            return 1
        if work_dir.is_relative_to(corpus_root):
            _emit_json({"error": {"type": "ValueError", "message": "--work-dir must be outside --corpus-root"}})
            return 1
    if project_list is not None and not project_list.is_file():
        _emit_json({"error": {"type": "NotFound", "message": f"project list does not exist: {project_list}"}})
        return 1

    target_assets = asset_registry.resolve_target_assets(args.target_assets)
    requested = list(args.project or [])
    if args.projects:
        requested.append(args.projects)

    try:
        targets = _discover_batch_targets(corpus_root, project_list, requested)
    except (FileNotFoundError, ValueError, OSError) as exc:
        err_type = "NotFound" if isinstance(exc, FileNotFoundError) else type(exc).__name__
        _emit_json({"error": {"type": err_type, "message": str(exc)}})
        return 1

    for target in targets:
        if cfg_prepare.overlaps(target.path, out_dir):
            _emit_json({"error": {"type": "ValueError", "message": f"--out-dir must not overlap selected repository: {target.path}"}})
            return 1
        if cfg_prepare.overlaps(target.path, work_dir):
            _emit_json({"error": {"type": "ValueError", "message": f"--work-dir must not overlap selected repository: {target.path}"}})
            return 1

    out_dir.mkdir(parents=True, exist_ok=True)
    work_dir.mkdir(parents=True, exist_ok=True)
    analysis_root = out_dir / "analysis"
    analysis_root.mkdir(parents=True, exist_ok=True)

    asm_flags = {target.project_id: _has_asm_sources(target.path) for target in targets}
    # 预构建一次 plan9-cfg 提取器，避免并发与重复编译开销。
    prepare_root = next((target.path for target in targets if asm_flags[target.project_id]), None)
    if prepare_root is not None:
        try:
            cfg_prepare.prepare(prepare_root, work_dir, args.build_go, args.goproxy, args.gosumdb)
        except (OSError, ValueError, RuntimeError) as exc:
            _emit_json({"error": {"type": type(exc).__name__, "message": str(exc)}})
            return 1

    results: List[Dict[str, Any]] = []
    if args.jobs <= 1:
        for target in targets:
            results.append(_analyze_corpus_repo(
                target,
                has_asm=asm_flags[target.project_id],
                analysis_root=analysis_root,
                work_dir=work_dir,
                args=args,
                target_assets=target_assets,
            ))
    else:
        with concurrent.futures.ThreadPoolExecutor(max_workers=args.jobs) as pool:
            futures = {
                pool.submit(
                    _analyze_corpus_repo,
                    target,
                    has_asm=asm_flags[target.project_id],
                    analysis_root=analysis_root,
                    work_dir=work_dir,
                    args=args,
                    target_assets=target_assets,
                ): target.project_id
                for target in targets
            }
            by_id: Dict[str, Dict[str, Any]] = {}
            for fut in concurrent.futures.as_completed(futures):
                rec = fut.result()
                by_id[rec["project"]] = rec
            results = [by_id[target.project_id] for target in targets]

    opcode_gaps: Counter = Counter()
    opcode_functions: Dict[str, set] = {}
    opcode_projects: Dict[str, set] = {}
    propagated_roots: Counter = Counter()
    root_projects: Dict[str, set] = {}
    gap_reasons: Counter = Counter()
    residual_clusters: Counter = Counter()
    residual_samples: Dict[str, Any] = {}

    audit = None
    audit_graph = None
    if args.audit:
        asset_gaps.load_policy()
        audit_graph = plan9_asset_graph.build_graph(target_assets=target_assets)
        errors = [d for d in audit_graph["diagnostics"] if d["severity"] == "error"]
        if errors:
            _emit_json({"error": {"type": "AssetGraphError", "message": f"asset graph errors: {errors[:3]}"}})
            return 1
        audit = asset_gaps.Audit(audit_graph, examples=True, target_assets=target_assets)

    for entry in results:
        if entry["status"] in ("complete", "partial") and entry["function_count"] > 0:
            _aggregate_project_metrics(
                entry,
                opcode_gaps=opcode_gaps,
                opcode_functions=opcode_functions,
                opcode_projects=opcode_projects,
                propagated_roots=propagated_roots,
                root_projects=root_projects,
                gap_reasons=gap_reasons,
                residual_clusters=residual_clusters,
                residual_samples=residual_samples,
                audit=audit,
            )

    csv_path = out_dir / "projects.csv"
    fieldnames = [
        "project", "status", "function_count", "reachable_ops", "gap_count",
        "bound_ops", "direct_gaps", "propagated_gaps", "unknown_relations",
        "duration_sec", "error", "path",
    ]
    with csv_path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames)
        writer.writeheader()
        for row in results:
            writer.writerow({k: row[k] for k in fieldnames})

    status_counts = Counter(r["status"] for r in results)
    total_ops = sum(r["reachable_ops"] for r in results)
    total_bound = sum(r["bound_ops"] for r in results)
    total_gaps = sum(r["gap_count"] for r in results)
    summary: Dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "corpus_root": str(corpus_root) if corpus_root is not None else None,
        "project_list": str(project_list) if project_list is not None else None,
        "out_dir": str(out_dir),
        "mode": "L0-L4" if target_assets else "L0-L3",
        "target_assets": str(target_assets) if target_assets else None,
        "assets_sha256": analysis_report.assets_digest(target_assets),
        "counts": {
            "total": len(results),
            "complete": status_counts.get("complete", 0),
            "partial": status_counts.get("partial", 0),
            "unsupported": status_counts.get("unsupported", 0),
            "no_active": status_counts.get("no-active", 0),
            "skipped": status_counts.get("skipped", 0),
            "error": status_counts.get("error", 0),
        },
        "totals": {
            "functions": sum(r["function_count"] for r in results),
            "reachable_ops": total_ops,
            "gaps": total_gaps,
            "bound_ops": total_bound,
            "direct_gaps": sum(r["direct_gaps"] for r in results),
            "propagated_gaps": sum(r["propagated_gaps"] for r in results),
            "unknown_relations": sum(r["unknown_relations"] for r in results),
            "op_modelled_ratio": round((total_ops - total_gaps) / total_ops, 4) if total_ops else 0.0,
            "op_bound_ratio": round(total_bound / total_ops, 4) if total_ops else 0.0,
        },
        "top_direct_gap_opcodes": [
            {
                "opcode": code,
                "count": cnt,
                "functions": len(opcode_functions.get(code, ())),
                "projects": len(opcode_projects.get(code, ())),
            }
            for code, cnt in opcode_gaps.most_common(30)
        ],
        "top_propagated_roots": [
            {
                "root": root_code,
                "count": cnt,
                "projects": len(root_projects.get(root_code, ())),
            }
            for root_code, cnt in propagated_roots.most_common(30)
        ],
        "top_gap_reasons": [
            {"reason": reason, "count": cnt}
            for reason, cnt in gap_reasons.most_common(20)
        ],
        "top_residual_clusters": [
            {
                "cluster": cluster,
                "count": cnt,
                "sample": residual_samples[cluster],
            }
            for cluster, cnt in residual_clusters.most_common(30)
        ],
        "projects_csv": str(csv_path),
        "projects": results,
    }

    if audit is not None:
        audit_doc = audit.result()
        audit_path = out_dir / "audit.json"
        audit_path.write_text(json.dumps(audit_doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        summary["audit"] = {
            "audit_file": str(audit_path),
            "totals": audit_doc["totals"],
            "unobserved_rules_count": len(audit_doc["unobserved_rules"]),
            "unclassified": audit_doc["unclassified"],
            "top_findings": audit_doc["findings"][:20],
        }

    summary_path = out_dir / "summary.json"
    summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    summary["summary_json"] = str(summary_path)
    _emit_json(summary)
    return 0


def _cmd_query(args: argparse.Namespace) -> int:
    cpg_path = args.cpg.resolve()
    cpg = json.loads(cpg_path.read_text(encoding="utf-8"))
    try:
        current, flow = brief._rebuild_for_query(cpg, consume=True)
        documents = brief._query_regions(current, flow, args.function, args.region or [])
    except brief.QueryError as exc:
        if args.json:
            _emit_json(exc.document())
        else:
            sys.stderr.write(f"query: {exc}\n" + "".join(f"  {k}: {v}\n" for k, v in exc.detail.items()))
        return 1

    if args.json:
        if len(documents) == 1:
            _emit_json(documents[0])
        else:
            _emit_json(documents, indent=None)
    else:
        sys.stdout.write("\n\n".join(brief.render_query(doc) for doc in documents) + "\n")
    return 0


def _cmd_audit(args: argparse.Namespace) -> int:
    try:
        asset_gaps.load_policy()
        target_assets = asset_registry.resolve_target_assets(getattr(args, "target_assets", None))
        graph = plan9_asset_graph.build_graph(target_assets=target_assets)
        errors = [d for d in graph["diagnostics"] if d["severity"] == "error"]
        if args.audit_cmd == "gaps":
            if errors:
                raise ValueError(f"资产依赖图存在未解决错误: {errors[:3]}")
            result = asset_audit.project_audit(graph, args.analysis_dir, args.function, target_assets=target_assets)
        elif args.audit_cmd == "impact":
            result = plan9_asset_graph.impact(graph, args.node, args.direction, transitive=not args.direct)
            if errors:
                result["errors"] = errors
        else:
            result = graph
            if errors:
                result["errors"] = errors
        _emit_json(result)
        return int(bool(errors))
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        _emit_json({"error": {"type": type(exc).__name__, "message": str(exc)}})
        return 1


def _cmd_render_cfg(args: argparse.Namespace) -> int:
    if args.max_blocks < 1:
        _emit_json({"error": {"type": "ValueError", "message": "--max-blocks must be positive"}})
        return 1
    try:
        data = json.loads(args.input.read_text(encoding="utf-8"))
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(cfg_render.render(data, args.max_blocks), encoding="utf-8")
    except (AttributeError, KeyError, OSError, TypeError, ValueError) as exc:
        _emit_json({"error": {"type": type(exc).__name__, "message": str(exc)}})
        return 1
    _emit_json({"status": "ok", "input": str(args.input.resolve()), "output": str(args.output.resolve())})
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="plan9_analyzer.py",
        description="AMD64 Plan 9 assembly static analyzer (standalone L0-L3 + optional L4 target matching).",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_ver = sub.add_parser("version", help="Print analyzer version, asset counts and digest")
    p_ver.add_argument("--target-assets", type=Path, default=None, help="Optional external L4 target assets directory")
    p_ver.add_argument("--build-go", help="Explicit Go >= 1.23 binary path for environment inspection")
    p_ver.set_defaults(func=_cmd_version)

    p_prep = sub.add_parser("prepare", help="Build or verify the cached vendored Go plan9-cfg extractor")
    p_prep.add_argument("--project-root", type=Path, required=True, help="Go repository path")
    p_prep.add_argument("--work-dir", type=Path, required=True, help="External working directory for build cache")
    p_prep.add_argument("--build-go", help="Explicit Go >= 1.23 launcher path")
    p_prep.add_argument("--goproxy", default="off", help="Helper-module GOPROXY (default: off)")
    p_prep.add_argument("--gosumdb", default="off", help="Helper-module GOSUMDB (default: off)")
    p_prep.add_argument("--force", action="store_true", help="Force rebuild plan9-cfg binary")
    p_prep.set_defaults(func=_cmd_prepare)

    p_cls = sub.add_parser("classify", help="Classify candidate .s files by go/build architecture constraints")
    p_cls.add_argument("--project-root", type=Path, required=True, help="Go repository path")
    p_cls.add_argument("--work-dir", type=Path, required=True, help="External working directory")
    p_cls.add_argument("--file", action="append", default=[], help="Relative .s path to classify (repeatable; defaults to all *.s)")
    p_cls.add_argument("--build-go", help="Explicit Go >= 1.23 launcher path")
    p_cls.add_argument("--go-version", default="", help="Target go version (e.g. go1.23)")
    p_cls.add_argument("--tags", default="", help="Comma-separated build tags")
    p_cls.add_argument("--amd64-level", type=int, default=1, choices=range(1, 5), help="GOAMD64 level (1-4)")
    p_cls.add_argument("--cgo", action="store_true", help="Enable CGO in build constraint evaluation")
    p_cls.add_argument("--goproxy", default="off", help="Helper-module GOPROXY (default: off)")
    p_cls.add_argument("--gosumdb", default="off", help="Helper-module GOSUMDB (default: off)")
    p_cls.set_defaults(func=_cmd_classify)

    p_fp = sub.add_parser("for-plan", help="Publish replayable CPG, briefs and evidence for one package under <work-dir>/analysis/<tag>")
    p_fp.add_argument("--project-root", type=Path, required=True, help="Go repository root")
    p_fp.add_argument("--work-dir", type=Path, required=True, help="External working directory")
    p_fp.add_argument("--tag", required=True, help="Target slug published under cpg/<tag>/ and analysis/<tag>/")
    p_fp.add_argument("--package-dir", type=Path,
                      help="Project-relative package selecting active AMD64 sources and ARM64 peers (mutually exclusive with --amd64/--arm64)")
    p_fp.add_argument("--amd64", type=Path, action="append", default=[], help="Explicit relative .s file (repeatable)")
    p_fp.add_argument("--arm64", type=Path, action="append", default=[], help="Explicit relative .s file (repeatable)")
    p_fp.add_argument("--layout-dir", type=Path, action="append", default=[],
                      help="Project-relative Go directory for AMD64 frames and go_asm.h offsets (repeatable, does not select other assembly)")
    p_fp.add_argument("--extractor", type=Path,
                      help="Prepared plan9-cfg executable; built or reused from cache when omitted")
    p_fp.add_argument("--module")
    p_fp.add_argument("--revision")
    p_fp.add_argument("--go-version", help="Effective project Go version (default: project go env GOVERSION)")
    p_fp.add_argument("--project-go", default="go", help="Project Go executable for version lookup")
    p_fp.add_argument("--tags", default="", help="Comma-separated project build tags")
    p_fp.add_argument("--amd64-level", type=int, default=1, choices=range(1, 5), help="GOAMD64 level (1-4)")
    p_fp.add_argument("--cgo", action="store_true", help="Enable CGO in build constraint evaluation")
    p_fp.add_argument("--baseline-tag", default=cfg_run.DEFAULT_BASELINE_TAG,
                      help="Negative build tag for pure-Go baseline (pass '' to disable)")
    p_fp.add_argument("--build-go", help="Explicit Go >= 1.23 launcher path used when preparing the extractor")
    p_fp.add_argument("--goproxy", default="off", help="Helper-module GOPROXY (default: off)")
    p_fp.add_argument("--gosumdb", default="off", help="Helper-module GOSUMDB (default: off)")
    p_fp.add_argument("--target-assets", type=Path, default=None, help="Optional external L4 target-mapping assets directory")
    p_fp.set_defaults(func=_cmd_for_plan)

    p_ana = sub.add_parser("analyze", help="Run full static analysis on one Go project or existing cpg.json")
    p_ana.add_argument("--project-root", type=Path, help="Go repository root")
    p_ana.add_argument("--cpg", type=Path, help="Existing cpg.json to replay without source/Go")
    p_ana.add_argument("--work-dir", type=Path, help="External working directory (optional when --out-dir is passed)")
    p_ana.add_argument("--out-dir", type=Path, help="Explicit output directory for index/briefs/per-function JSON")
    p_ana.add_argument("--tag", help="Analysis tag under <work-dir>/analysis/<tag>/ when --out-dir is omitted")
    p_ana.add_argument("--amd64", type=Path, action="append", default=[], help="Explicit relative .s file (repeatable)")
    p_ana.add_argument("--function", help="Filter output to a single function symbol or function ID")
    p_ana.add_argument("--summary-only", action="store_true", help="Emit stdout summary JSON only without writing files")
    p_ana.add_argument("--save-cpg", action="store_true", help="Save cpg.json alongside analysis outputs")
    p_ana.add_argument("--build-go", help="Explicit Go >= 1.23 launcher path")
    p_ana.add_argument("--go-version", help="Build-constraint Go version (e.g. go1.23)")
    p_ana.add_argument("--tags", default="", help="Comma-separated project build tags")
    p_ana.add_argument("--amd64-level", type=int, default=1, choices=range(1, 5), help="GOAMD64 level (1-4)")
    p_ana.add_argument("--cgo", action="store_true", help="Enable CGO in build constraint evaluation")
    p_ana.add_argument("--baseline-tag", default=cfg_run.DEFAULT_BASELINE_TAG, help="Negative build tag for pure-Go baseline (pass '' to disable)")
    p_ana.add_argument("--target-assets", type=Path, default=None, help="Optional external target-mapping assets directory for L4 matching")
    p_ana.set_defaults(func=_cmd_analyze)

    p_bat = sub.add_parser("batch", help="Batch-analyze a directory or list of Go repositories read-only and aggregate gaps/residuals")
    p_bat.add_argument("--corpus-root", type=Path, default=None, help="Directory containing Go repositories (flat or <owner>/<repo> layout)")
    p_bat.add_argument("--project-list", type=Path, default=None, help="File listing repository paths (absolute, or relative to --corpus-root); ignores blank lines and # comments")
    p_bat.add_argument("--out-dir", type=Path, required=True, help="Output directory (outside --corpus-root and selected repos)")
    p_bat.add_argument("--work-dir", type=Path, help="Shared Go build cache directory (defaults to <out-dir>/_work)")
    p_bat.add_argument("--project", action="append", default=[], help="Filter to specific repo (owner/repo, owner__repo, or unique basename; repeatable)")
    p_bat.add_argument("--projects", help="Comma-separated repo selectors (owner/repo, owner__repo, or unique basename)")
    p_bat.add_argument("--timeout", type=int, default=300, help="Per-project timeout in seconds (default: 300)")
    p_bat.add_argument("--jobs", "-j", type=int, default=1, help="Parallel project worker count (default: 1)")
    p_bat.add_argument("--build-go", help="Explicit Go >= 1.23 launcher path")
    p_bat.add_argument("--go-version", help="Build-constraint Go version")
    p_bat.add_argument("--tags", default="", help="Comma-separated build tags")
    p_bat.add_argument("--amd64-level", type=int, default=1, choices=range(1, 5), help="GOAMD64 level (1-4)")
    p_bat.add_argument("--cgo", action="store_true", help="Enable CGO")
    p_bat.add_argument("--baseline-tag", default=cfg_run.DEFAULT_BASELINE_TAG, help="Negative build tag for pure-Go baseline")
    p_bat.add_argument("--goproxy", default="off", help="Helper-module GOPROXY (default: off)")
    p_bat.add_argument("--gosumdb", default="off", help="Helper-module GOSUMDB (default: off)")
    p_bat.add_argument("--target-assets", type=Path, default=None, help="Optional external L4 target-mapping assets directory")
    p_bat.add_argument("--save-cpg", action="store_true", help="Keep cpg.json in each project analysis directory")
    p_bat.add_argument("--audit", action="store_true", help="Run cross-project Audit attribution and write audit.json")
    p_bat.set_defaults(func=_cmd_batch)

    p_qry = sub.add_parser("query", help="Query dataflow/instruction slices for a function or region in cpg.json")
    p_qry.add_argument("--cpg", type=Path, required=True, help="Path to cpg.json")
    p_qry.add_argument("--function", required=True, help="Function name or function_id")
    p_qry.add_argument("--region", action="append", help="Loop ID, body, or slice-<site_id> (repeatable)")
    p_qry.add_argument("--json", action="store_true", help="Print structured JSON instead of text report")
    p_qry.set_defaults(func=_cmd_query)

    p_aud = sub.add_parser("audit", help="Inspect asset dependency graph, rule impact, or project gap attribution")
    aud_sub = p_aud.add_subparsers(dest="audit_cmd", required=True)
    p_aud_g = aud_sub.add_parser("graph", help="Output asset dependency graph JSON")
    p_aud_g.add_argument("--target-assets", type=Path, default=None, help="Optional external L4 target assets directory")
    p_aud_i = aud_sub.add_parser("impact", help="Trace upstream/downstream impact of an asset graph node")
    p_aud_i.add_argument("--node", required=True, help="Typed node ID (e.g. rule:indexed-read-before-write)")
    p_aud_i.add_argument("--direction", choices=("upstream", "downstream", "both"), default="both")
    p_aud_i.add_argument("--direct", action="store_true", help="Only return 1-hop neighbors")
    p_aud_i.add_argument("--target-assets", type=Path, default=None, help="Optional external L4 target assets directory")
    p_aud_gaps = aud_sub.add_parser("gaps", help="Run Audit attribution on an existing analysis directory")
    p_aud_gaps.add_argument("--analysis-dir", type=Path, required=True, help="Analysis directory containing index.json")
    p_aud_gaps.add_argument("--function", help="Filter attribution to one function_id")
    p_aud_gaps.add_argument("--target-assets", type=Path, default=None, help="Optional external L4 target assets directory")
    p_aud.set_defaults(func=_cmd_audit)

    p_ren = sub.add_parser("render-cfg", help="Render Mermaid CFG Markdown from cpg.json / cfg.json")
    p_ren.add_argument("--input", type=Path, required=True, help="Input CFG/CPG JSON")
    p_ren.add_argument("--output", type=Path, required=True, help="Output Markdown path")
    p_ren.add_argument("--max-blocks", type=int, default=cfg_render.DEFAULT_BLOCKS_PER_DIAGRAM, help="Max basic blocks per diagram")
    p_ren.set_defaults(func=_cmd_render_cfg)

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
