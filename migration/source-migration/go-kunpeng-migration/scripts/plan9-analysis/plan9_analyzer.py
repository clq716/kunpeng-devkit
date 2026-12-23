#!/usr/bin/env python3
"""离线提取 AMD64 Plan 9 汇编的 L0-L3 语义、数据流和结构模式。"""

import argparse
import concurrent.futures
import csv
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
from contextlib import nullcontext
from pathlib import Path
from typing import Any, Dict, List, NamedTuple, Optional, Tuple

_SRC_DIR = Path(__file__).resolve().parent
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

from analyzer_common import ANALYSIS_ASSETS_DIR, TOOL_ROOT, ensure_import_paths  # noqa: E402

ensure_import_paths()

import analysis_report  # noqa: E402
import analyze as cfg_analyze  # noqa: E402
import asset_audit  # noqa: E402
import asset_gaps  # noqa: E402
import brief  # noqa: E402
import plan9_asset_graph  # noqa: E402
import prepare as cfg_prepare  # noqa: E402
import render as cfg_render  # noqa: E402
import run as cfg_run  # noqa: E402

SCHEMA_VERSION = analysis_report.SCHEMA_VERSION
COVERAGE_LEVELS = ("L1", "L2", "L3", "unknown")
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
    counts = _count_analysis_assets()
    payload: Dict[str, Any] = {
        "tool": "plan9-analyzer",
        "schema_version": SCHEMA_VERSION,
        "tool_root": str(TOOL_ROOT),
        "assets_dir": str(ANALYSIS_ASSETS_DIR),
        "analysis_asset_counts": counts,
        "analysis_assets_total": sum(counts.values()),
        "mode": "L0-L3",
        "assets_sha256": analysis_report.assets_digest(),
        "engine_sha256": analysis_report.engine_digest(),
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


def _cmd_classify(args: argparse.Namespace) -> int:
    project = args.project_root.resolve()
    work = args.work_dir.resolve()
    try:
        if not project.is_dir():
            raise cfg_prepare.PreparationError(f"project root is not a directory: {project}")
        if args.include_auxiliary and args.file:
            raise ValueError("--include-auxiliary cannot be combined with --file")
        if args.file and (args.exclude_file or args.exclude_preflight):
            raise ValueError("--exclude-file/--exclude-preflight cannot be combined with --file")
        files = (
            [str(f) for f in args.file]
            if args.file
            else [
                p.as_posix() for p in cfg_analyze._list_asm_candidates(
                    project, args.include_auxiliary, cfg_analyze._resolve_exclude_files(args)
                )
            ]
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


def _cmd_analyze(args: argparse.Namespace) -> int:
    result = cfg_analyze.run_analysis(args)
    _emit_json(result)
    return int("error" in result)


class _BatchTarget(NamedTuple):
    project_id: str
    label: str
    path: Path


def _has_asm_sources(repo_dir: Path, include_auxiliary: bool = False, exclude_files=None) -> bool:
    return next(cfg_analyze._iter_asm_candidates(repo_dir, include_auxiliary, exclude_files), None) is not None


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


def _scan_corpus_entries(
    corpus_root: Path, include_auxiliary: bool = False, exclude_files=None
) -> List[Tuple[str, Path]]:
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
                if _has_repo_marker(child) or _has_asm_sources(child, include_auxiliary, exclude_files):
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


def _is_extraction_root(corpus_root: Path) -> bool:
    """提取语料根同时具备 index.json、projects/ 与 packages.jsonl 三个标记。"""
    return ((corpus_root / "index.json").is_file()
            and (corpus_root / "projects").is_dir()
            and (corpus_root / "packages.jsonl").is_file())


def _validate_extraction_project_id(project_id: Any) -> Tuple[str, str]:
    """提取索引的 project_id 必须是规范非空的 <owner>/<repo>；返回目录名两段。"""
    if not isinstance(project_id, str) or project_id.count("/") != 1 or project_id != project_id.strip():
        raise ValueError(f"extraction index project_id must be '<owner>/<repo>': {project_id!r}")
    owner, repo = project_id.split("/")
    if any(not part or part in (".", "..") or "\\" in part or part != part.strip() for part in (owner, repo)):
        raise ValueError(f"extraction index project_id must be '<owner>/<repo>': {project_id!r}")
    return owner, repo


def _load_extraction_entries(corpus_root: Path) -> List[Tuple[str, Path]]:
    """从提取根 index.json 读取项目清单并校验真实 src 目录、越界与重复。

    只信 project_id 与根内 projects/<owner>/<repo>/src；不读 source_repo_path，
    不用 arch_summary 决定构建判定。
    """
    if (corpus_root / "index.json").is_symlink():
        raise ValueError("extraction index must be a regular file inside the corpus root")
    index = asset_gaps.read(corpus_root / "index.json")
    projects = index.get("projects") if isinstance(index, dict) else None
    if not isinstance(projects, list) or not projects:
        raise ValueError(f"extraction index lists no projects: {corpus_root / 'index.json'}")
    entries: List[Tuple[str, Path]] = []
    seen_ids: set = set()
    seen_paths: set = set()
    for item in projects:
        project_id = item.get("project_id") if isinstance(item, dict) else None
        owner, repo = _validate_extraction_project_id(project_id)
        if project_id in seen_ids:
            raise ValueError(f"duplicate project_id in extraction index: {project_id}")
        seen_ids.add(project_id)
        src = corpus_root / "projects" / owner / repo / "src"
        if not src.is_dir():
            raise FileNotFoundError(f"extraction project source directory missing: {src}")
        resolved = src.resolve()
        if not resolved.is_relative_to(corpus_root):
            raise ValueError(f"extraction project source escapes corpus root: {src} -> {resolved}")
        if resolved in seen_paths:
            raise ValueError(f"extraction project shares a source directory: {project_id} -> {resolved}")
        if resolved != src:
            raise ValueError(f"extraction project source must not be a symlink: {src}")
        seen_paths.add(resolved)
        entries.append((project_id, resolved))
    return entries


def _discover_batch_targets(
    corpus_root: Optional[Path],
    project_list: Optional[Path],
    requested: List[str],
    include_auxiliary: bool = False,
    exclude_files=None,
) -> List[_BatchTarget]:
    allow_fallback: bool
    if project_list is not None:
        raw_entries = _load_project_list(project_list, corpus_root)
        allow_fallback = False
    elif corpus_root is not None:
        extracted = _is_extraction_root(corpus_root)
        raw_entries = (
            _load_extraction_entries(corpus_root) if extracted
            else _scan_corpus_entries(corpus_root, include_auxiliary, exclude_files)
        )
        # 提取根只信 index.json，禁止 --project 绕过索引回退到根下任意目录。
        allow_fallback = not extracted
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
            matches = exact if exact else [t for t in candidates if t.label.rsplit("/", 1)[-1] == clean]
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


def _analyze_corpus_repo(
    target: _BatchTarget,
    *,
    has_asm: bool,
    analysis_root: Path,
    work_dir: Path,
    args: argparse.Namespace,
    built: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    name = target.project_id
    repo = target.path
    entry = {
        "project": name, "path": str(repo), "status": "skipped",
        "function_count": 0, "reachable_ops": 0, "gap_count": 0,
        "highest_level": dict.fromkeys(COVERAGE_LEVELS, 0),
        "direct_gaps": 0, "propagated_gaps": 0, "unknown_relations": 0,
        "duration_sec": 0.0, "error": "", "analysis_dir": None,
    }
    if not has_asm:
        return dict(entry, error="no_asm_files")
    if built is None:
        raise ValueError("missing batch extractor")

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
        "--scope", getattr(args, "scope", "repo-callstack"),
    ]
    # 各项目复用同一提取器与判定版本，无须重复构建。
    cmd.extend(["--extractor", built["binary"], "--build-go", built["go_launcher"],
                "--go-version", args.go_version or built["go_version"]])
    if args.cgo:
        cmd.append("--cgo")
    if args.include_auxiliary:
        cmd.append("--include-auxiliary")
    for rel in getattr(args, "exclude_file", None) or []:
        cmd.extend(["--exclude-file", str(rel)])
    if getattr(args, "exclude_preflight", None) is not None:
        cmd.extend(["--exclude-preflight", str(args.exclude_preflight)])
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
        return dict(entry, status="error", duration_sec=round(time.monotonic() - started, 3),
                    error=f"timeout after {args.timeout}s")
    entry["duration_sec"] = round(time.monotonic() - started, 3)

    payload: Dict[str, Any] = {}
    if proc.stdout.strip():
        try:
            payload = json.loads(proc.stdout)
        except ValueError:
            payload = {}

    if proc.returncode != 0:
        err_obj = payload.get("error") if isinstance(payload.get("error"), dict) else {}
        status = err_obj.get("type") or err_obj.get("status") or "error"
        if status not in ("unsupported", "no-active", "no-asm"):
            status = "error"
        message = err_obj.get("message") or proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
        return dict(entry, status=status, error=message[:400])

    # 只有本次成功发布了指定索引才暴露路径，不能让旧目录充当失败轮的输出。
    index_path = dest / "index.json"
    if (payload.get("schema_version") != SCHEMA_VERSION or payload.get("index") != str(index_path)
            or not index_path.is_file() or payload.get("status") not in ("complete", "partial")):
        return dict(entry, status="error", error="missing or incompatible analysis result")
    return dict(entry, status=payload["status"], function_count=payload["function_count"],
                analysis_dir=str(dest))


def _aggregate_project_metrics(
    entry: Dict[str, Any],
    *,
    opcode_gaps: Counter,
    opcode_functions: Dict[str, set],
    opcode_projects: Dict[str, set],
    propagated_roots: Counter,
    root_projects: Dict[str, set],
    gap_reasons: Counter,
    audit: Optional[Any],
) -> None:
    if not entry.get("analysis_dir"):
        return
    analysis_dir = Path(entry["analysis_dir"])
    index_path = analysis_dir / "index.json"
    index = _read_json(index_path)
    if (index.get("schema_version") != SCHEMA_VERSION or index.get("status") != entry["status"]
            or len(index["functions"]) != entry["function_count"]):
        raise ValueError(f"inconsistent analysis index: {index_path}")
    project_name = entry["project"]
    if audit is not None:
        audit.project(project_name, index.get("status", "complete"), index)

    for fn_item in index.get("functions", []):
        fn_dir = analysis_dir / fn_item["directory"]
        fn_id = fn_item.get("function_id", fn_item["directory"])
        if audit is not None:
            ops, _, gaps, origins = audit.inspect_with_origins(project_name, fn_dir, fn_item)

        cov = fn_item["coverage"]
        levels = cov["highest_level"]
        if set(levels) != set(COVERAGE_LEVELS) or sum(levels.values()) != cov["reachable"]:
            raise ValueError(f"inconsistent operation coverage: {fn_dir}")
        entry["reachable_ops"] += cov["reachable"]
        for level, count in levels.items():
            entry["highest_level"][level] += count
        entry["gap_count"] += int(fn_item.get("gaps", 0))
        entry["unknown_relations"] += int(fn_item.get("relation_unknown", 0))

        if not fn_item["gaps"]:
            continue
        if audit is None:
            ops, gaps = asset_gaps.gap_inputs(fn_dir, fn_item)
        ops_by_id = {row["id"]: row for row in ops}
        if audit is None:
            origins = asset_gaps.checked_origins(fn_dir, fn_item, ops_by_id)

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

    requested = list(args.project or [])
    if args.projects:
        requested.append(args.projects)

    try:
        excludes = cfg_analyze._resolve_exclude_files(args)
        targets = _discover_batch_targets(corpus_root, project_list, requested, args.include_auxiliary, excludes)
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

    asm_flags = {
        target.project_id: _has_asm_sources(target.path, args.include_auxiliary, excludes)
        for target in targets
    }
    # 预构建一次 plan9-cfg 提取器，避免并发与重复编译开销。
    prepare_root = next((target.path for target in targets if asm_flags[target.project_id]), None)
    built = None
    if prepare_root is not None:
        try:
            built = cfg_prepare.prepare(prepare_root, work_dir, args.build_go, args.goproxy, args.gosumdb)
        except (OSError, ValueError, RuntimeError) as exc:
            _emit_json({"error": {"type": type(exc).__name__, "message": str(exc)}})
            return 1

    results: List[Dict[str, Any]] = []
    opcode_gaps: Counter = Counter()
    opcode_functions: Dict[str, set] = {}
    opcode_projects: Dict[str, set] = {}
    propagated_roots: Counter = Counter()
    root_projects: Dict[str, set] = {}
    gap_reasons: Counter = Counter()

    def analyze_target(target):
        return _analyze_corpus_repo(
            target, has_asm=asm_flags[target.project_id], analysis_root=analysis_root,
            work_dir=work_dir, args=args, built=built,
        )

    # 并发时先提交全部分析，主线程按输入顺序核验已发布的项目。首个缺口样例和同频排序依赖这个顺序。
    executor = concurrent.futures.ThreadPoolExecutor(max_workers=args.jobs) if args.jobs > 1 else nullcontext()
    with executor as pool:
        entries = pool.map(analyze_target, targets) if pool else [analyze_target(t) for t in targets]
        audit = None
        if args.audit:
            asset_gaps.load_policy()
            audit_graph = plan9_asset_graph.build_graph()
            errors = [d for d in audit_graph["diagnostics"] if d["severity"] == "error"]
            if errors:
                _emit_json({"error": {"type": "AssetGraphError", "message": f"asset graph errors: {errors[:3]}"}})
                return 1
            audit = asset_gaps.Audit(audit_graph, examples=True)

        for entry in entries:
            results.append(entry)
            if entry["status"] in ("complete", "partial") and entry["function_count"] > 0:
                _aggregate_project_metrics(
                    entry,
                    opcode_gaps=opcode_gaps,
                    opcode_functions=opcode_functions,
                    opcode_projects=opcode_projects,
                    propagated_roots=propagated_roots,
                    root_projects=root_projects,
                    gap_reasons=gap_reasons,
                    audit=audit,
                )

    # 审计开始后工具或资产可能发生变化。发布前重读，不能把旧审计结论绑定到新版本。
    assets_sha256 = analysis_report.assets_digest()
    engine_sha256 = analysis_report.engine_digest()
    if audit is not None and (audit.source_digest != assets_sha256 or audit.engine != engine_sha256):
        raise ValueError("analysis assets or engine changed during batch audit")

    csv_path = out_dir / "projects.csv"
    fieldnames = [
        "project", "status", "function_count", "reachable_ops", "gap_count",
        *COVERAGE_LEVELS, "direct_gaps", "propagated_gaps", "unknown_relations",
        "duration_sec", "error", "path",
    ]
    with csv_path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames)
        writer.writeheader()
        for row in results:
            values = {**row, **row["highest_level"]}
            writer.writerow({k: values[k] for k in fieldnames})

    status_counts = Counter(r["status"] for r in results)
    total_ops = sum(r["reachable_ops"] for r in results)
    levels = {level: sum(r["highest_level"][level] for r in results) for level in COVERAGE_LEVELS}
    total_gaps = sum(r["gap_count"] for r in results)
    if project_list is not None:
        corpus_mode = "project-list"
    elif corpus_root is not None and _is_extraction_root(corpus_root):
        corpus_mode = "extracted-index"
    else:
        corpus_mode = "directory-scan"
    summary: Dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "corpus_root": str(corpus_root) if corpus_root is not None else None,
        "project_list": str(project_list) if project_list is not None else None,
        "corpus_mode": corpus_mode,
        "include_auxiliary": args.include_auxiliary,
        "out_dir": str(out_dir),
        "mode": "L0-L3",
        "assets_sha256": assets_sha256,
        "engine_sha256": engine_sha256,
        "counts": {
            "total": len(results),
            "complete": status_counts.get("complete", 0),
            "partial": status_counts.get("partial", 0),
            "unsupported": status_counts.get("unsupported", 0),
            "no_asm": status_counts.get("no-asm", 0),
            "no_active": status_counts.get("no-active", 0),
            "skipped": status_counts.get("skipped", 0),
            "error": status_counts.get("error", 0),
        },
        "totals": {
            "functions": sum(r["function_count"] for r in results),
            "reachable_ops": total_ops,
            "gaps": total_gaps,
            "highest_level": levels,
            "direct_gaps": sum(r["direct_gaps"] for r in results),
            "propagated_gaps": sum(r["propagated_gaps"] for r in results),
            "unknown_relations": sum(r["unknown_relations"] for r in results),
            "op_modelled_ratio": round((total_ops - levels["unknown"]) / total_ops, 4) if total_ops else 0.0,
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
        graph = plan9_asset_graph.build_graph()
        errors = [d for d in graph["diagnostics"] if d["severity"] == "error"]
        if args.audit_cmd == "gaps":
            if errors:
                raise ValueError(f"资产依赖图存在未解决错误: {errors[:3]}")
            result = asset_audit.project_audit(graph, args.analysis_dir, args.function)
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
        description="AMD64 Plan 9 assembly static analyzer (L0-L3).",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_ver = sub.add_parser("version", help="Print analyzer version, asset counts and digest")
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
    cfg_analyze.add_discovery_argument(p_cls)
    p_cls.add_argument("--file", action="append", default=[], help="Relative .s path to classify (repeatable; defaults to all *.s)")
    p_cls.add_argument("--build-go", help="Explicit Go >= 1.23 launcher path")
    p_cls.add_argument("--go-version", default="", help="Target go version (e.g. go1.23)")
    p_cls.add_argument("--tags", default="", help="Comma-separated build tags")
    p_cls.add_argument("--amd64-level", type=int, default=1, choices=range(1, 5), help="GOAMD64 level (1-4)")
    p_cls.add_argument("--cgo", action="store_true", help="Enable CGO in build constraint evaluation")
    p_cls.add_argument("--goproxy", default="off", help="Helper-module GOPROXY (default: off)")
    p_cls.add_argument("--gosumdb", default="off", help="Helper-module GOSUMDB (default: off)")
    p_cls.set_defaults(func=_cmd_classify)

    p_ana = sub.add_parser("analyze", help="Run full static analysis on one Go project or existing cpg.json")
    cfg_analyze.add_arguments(p_ana)
    p_ana.set_defaults(func=_cmd_analyze)

    p_bat = sub.add_parser("batch", help="Batch-analyze a directory or list of Go repositories read-only and aggregate coverage and gaps")
    p_bat.add_argument("--corpus-root", type=Path, default=None, help="Directory containing Go repositories (flat or <owner>/<repo> layout); a root holding index.json + projects/ + packages.jsonl is treated as an extracted corpus and validated against its index")
    cfg_analyze.add_discovery_argument(p_bat)
    p_bat.add_argument("--project-list", type=Path, default=None, help="File listing repository paths (absolute, or relative to --corpus-root); ignores blank lines and # comments")
    p_bat.add_argument("--out-dir", type=Path, required=True, help="Output directory (outside --corpus-root and selected repos)")
    p_bat.add_argument("--work-dir", type=Path, help="Shared Go build cache directory (defaults to <out-dir>/_work)")
    p_bat.add_argument("--project", action="append", default=[], help="Filter to specific repo (owner/repo, owner__repo, or unique basename; repeatable); extracted-corpus roots match index entries only")
    p_bat.add_argument("--projects", help="Comma-separated repo selectors (owner/repo, owner__repo, or unique basename)")
    p_bat.add_argument("--timeout", type=int, default=300, help="Per-project timeout in seconds (default: 300)")
    p_bat.add_argument("--jobs", "-j", type=int, default=1, help="Parallel project worker count (default: 1)")
    p_bat.add_argument("--build-go", help="Explicit Go >= 1.23 launcher path")
    p_bat.add_argument("--go-version", help="Build-constraint Go version")
    p_bat.add_argument("--tags", default="", help="Comma-separated build tags")
    p_bat.add_argument("--amd64-level", type=int, default=1, choices=range(1, 5), help="GOAMD64 level (1-4)")
    p_bat.add_argument("--cgo", action="store_true", help="Enable CGO")
    p_bat.add_argument("--baseline-tag", default=cfg_run.DEFAULT_BASELINE_TAG, help="Negative build tag for pure-Go baseline")
    p_bat.add_argument("--scope", choices=cfg_analyze.SCOPE_MODES, default="repo-callstack", help="Function admission scope mode")
    p_bat.add_argument("--goproxy", default="off", help="Helper-module GOPROXY (default: off)")
    p_bat.add_argument("--gosumdb", default="off", help="Helper-module GOSUMDB (default: off)")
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
    aud_sub.add_parser("graph", help="Output asset dependency graph JSON")
    p_aud_i = aud_sub.add_parser("impact", help="Trace upstream/downstream impact of an asset graph node")
    p_aud_i.add_argument("--node", required=True, help="Typed node ID (e.g. rule:indexed-read-before-write)")
    p_aud_i.add_argument("--direction", choices=("upstream", "downstream", "both"), default="both")
    p_aud_i.add_argument("--direct", action="store_true", help="Only return 1-hop neighbors")
    p_aud_gaps = aud_sub.add_parser("gaps", help="Run Audit attribution on an existing analysis directory")
    p_aud_gaps.add_argument("--analysis-dir", type=Path, required=True, help="Analysis directory containing index.json")
    p_aud_gaps.add_argument("--function", help="Filter attribution to one function_id")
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
    try:
        return int(args.func(args))
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.SubprocessError) as exc:
        _emit_json({"error": {"type": type(exc).__name__, "message": str(exc)}})
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
