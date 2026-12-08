#!/usr/bin/env python3
"""Cluster-level state machine, 12-hour budget controller, bundle exporter, and progress board.

Enables unattended 200-repo / 12-hour asset harvesting without context bloat or
infinite retry loops:
  - corpus/cluster_state.json: per-cluster status + retry circuit breaker
  - run_checkpoint.json: soft/hard wall-clock budget & coverage history
  - bundles/<cluster-id>.json: slim per-cluster exemplars (asm + pure-Go oracle)
  - reports/PROGRESS.md: rolling execution dashboard

Python 3.9+ stdlib only. Non-interactive, JSON stdout.
"""

from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timezone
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
import oracle_extractor  # noqa: E402
import target_bridge  # noqa: E402

CLUSTER_STATUSES = ("pending", "in_progress", "promoted", "rejected", "skipped", "covered")


def _utc_now(epoch: Optional[float] = None) -> str:
    ts = epoch if epoch is not None else time.time()
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".tmp.{os.getpid()}")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _atomic_write_json(path: Path, payload: Dict[str, Any]) -> None:
    _atomic_write_text(path, json.dumps(payload, indent=2, ensure_ascii=False) + "\n")


def checkpoint_path(work_dir: Path) -> Path:
    return work_dir.resolve() / "run_checkpoint.json"


def cluster_state_path(work_dir: Path) -> Path:
    return work_dir.resolve() / "corpus" / "cluster_state.json"


def corpus_index_path(work_dir: Path) -> Path:
    return work_dir.resolve() / "corpus" / "global_corpus_index.json"


def load_checkpoint(work_dir: Path) -> Optional[Dict[str, Any]]:
    p = checkpoint_path(work_dir)
    if not p.is_file():
        return None
    return json.loads(p.read_text(encoding="utf-8"))


def budget_init(
    work_dir: Path,
    max_hours: float = 12.0,
    soft_margin_minutes: float = 20.0,
    max_attempts: int = 2,
    batch_size: int = 5,
    stale_minutes: float = 45.0,
    resume: bool = False,
) -> Dict[str, Any]:
    work_dir = work_dir.resolve()
    work_dir.mkdir(parents=True, exist_ok=True)
    existing = load_checkpoint(work_dir)
    now = time.time()

    if resume and existing is not None:
        existing["resumed_at"] = _utc_now(now)
        existing["resume_count"] = int(existing.get("resume_count", 0)) + 1
        _atomic_write_json(checkpoint_path(work_dir), existing)
        return {"ok": True, "resumed": True, **existing}

    total_sec = max(60.0, max_hours * 3600.0)
    margin_sec = max(0.0, min(soft_margin_minutes * 60.0, total_sec * 0.5))
    hard_dl = now + total_sec
    soft_dl = hard_dl - margin_sec

    doc = {
        "schema_version": 1,
        "started_at": _utc_now(now),
        "started_epoch": now,
        "hard_deadline_epoch": hard_dl,
        "soft_deadline_epoch": soft_dl,
        "max_hours": max_hours,
        "soft_margin_minutes": soft_margin_minutes,
        "max_attempts": max(1, max_attempts),
        "batch_size": max(1, batch_size),
        "stale_minutes": max(1.0, stale_minutes),
        "batches_completed": 0,
        "resume_count": 0,
        "coverage_history": [],
    }
    _atomic_write_json(checkpoint_path(work_dir), doc)
    return {"ok": True, "resumed": False, **doc}


def budget_check(work_dir: Path, now_epoch: Optional[float] = None) -> Dict[str, Any]:
    cp = load_checkpoint(work_dir)
    if cp is None:
        return {
            "ok": True,
            "configured": False,
            "soft_deadline_reached": False,
            "hard_deadline_reached": False,
            "can_start_new_batch": True,
        }
    now = now_epoch if now_epoch is not None else time.time()
    started = float(cp["started_epoch"])
    hard_dl = float(cp["hard_deadline_epoch"])
    soft_dl = float(cp["soft_deadline_epoch"])
    rem_hard = hard_dl - now
    rem_soft = soft_dl - now
    soft_hit = now >= soft_dl
    hard_hit = now >= hard_dl
    return {
        "ok": True,
        "configured": True,
        "now_epoch": now,
        "elapsed_seconds": round(max(0.0, now - started), 2),
        "remaining_seconds": round(rem_hard, 2),
        "remaining_to_soft_seconds": round(rem_soft, 2),
        "soft_deadline_epoch": soft_dl,
        "hard_deadline_epoch": hard_dl,
        "soft_deadline_reached": soft_hit,
        "hard_deadline_reached": hard_hit,
        "can_start_new_batch": not soft_hit and not hard_hit,
    }


def _cluster_status_counts(state: Dict[str, Any]) -> Dict[str, int]:
    counts: Dict[str, int] = {s: 0 for s in CLUSTER_STATUSES}
    for entry in (state.get("clusters") or {}).values():
        st = entry.get("status", "pending")
        counts[st] = counts.get(st, 0) + 1
    return counts


def sync_clusters(
    work_dir: Path,
    max_attempts: Optional[int] = None,
    stale_minutes: Optional[float] = None,
    now_epoch: Optional[float] = None,
) -> Dict[str, Any]:
    work_dir = work_dir.resolve()
    idx_file = corpus_index_path(work_dir)
    if not idx_file.is_file():
        raise FileNotFoundError(f"Global corpus index not found: {idx_file}; run arch_pair_diff.py first.")
    idx_doc = json.loads(idx_file.read_text(encoding="utf-8"))
    cp = load_checkpoint(work_dir)

    eff_max_attempts = max_attempts if max_attempts is not None else int((cp or {}).get("max_attempts", 2))
    eff_stale_min = stale_minutes if stale_minutes is not None else float((cp or {}).get("stale_minutes", 45.0))
    now = now_epoch if now_epoch is not None else time.time()

    st_file = cluster_state_path(work_dir)
    if st_file.is_file():
        state = json.loads(st_file.read_text(encoding="utf-8"))
    else:
        state = {
            "schema_version": 1,
            "created_at": _utc_now(now),
            "updated_at": _utc_now(now),
            "max_attempts": eff_max_attempts,
            "clusters": {},
        }
    state["max_attempts"] = eff_max_attempts

    clusters_map: Dict[str, Dict[str, Any]] = state.setdefault("clusters", {})
    added = 0
    recovered_stale = 0
    newly_covered = 0

    for c in idx_doc.get("clusters") or []:
        cid = c["cluster_id"]
        is_cov = c.get("primary_bucket") == "covered"
        common_meta = {
            "cluster_id": cid,
            "family_key": c.get("family_key", ""),
            "representative_name": c.get("representative_name", ""),
            "value_score": c.get("value_score", 0),
            "repo_count": c.get("repo_count", 0),
            "repos": c.get("repos") or [],
            "primary_bucket": c.get("primary_bucket", "missing-operator"),
            "matched_operator": c.get("matched_operator"),
            "variant_triage": (c.get("intra_cluster_diff") or {}).get("variant_triage", "single_source"),
            "has_dual_arch": bool(c.get("has_dual_arch")),
            "has_pure_go_oracle": bool(c.get("has_pure_go_oracle")),
        }
        existing = clusters_map.get(cid)
        if existing is None:
            clusters_map[cid] = {
                **common_meta,
                "status": "covered" if is_cov else "pending",
                "attempts": 0,
                "circuit_broken": False,
                "asset_id": None,
                "batch_id": None,
                "last_error": None,
                "updated_at": _utc_now(now),
                "updated_epoch": now,
                "history": [],
            }
            added += 1
        else:
            existing.update(common_meta)
            st = existing.get("status", "pending")
            if st == "in_progress":
                last_ep = float(existing.get("updated_epoch") or 0.0)
                if (now - last_ep) >= eff_stale_min * 60.0:
                    existing["status"] = "covered" if is_cov else "pending"
                    existing["last_error"] = f"recovered from stale in_progress after {eff_stale_min}m"
                    existing["updated_at"] = _utc_now(now)
                    existing["updated_epoch"] = now
                    existing.setdefault("history", []).append(
                        {"event": "recovered_stale", "at": _utc_now(now)}
                    )
                    recovered_stale += 1
            elif st == "pending" and is_cov:
                existing["status"] = "covered"
                existing["updated_at"] = _utc_now(now)
                existing["updated_epoch"] = now
                newly_covered += 1

    state["updated_at"] = _utc_now(now)
    _atomic_write_json(st_file, state)

    if cp is not None:
        hist = cp.setdefault("coverage_history", [])
        cov_pct = idx_doc.get("coverage_percent", 0.0)
        repos_n = idx_doc.get("repos_analyzed", 0)
        if not hist or hist[-1].get("coverage_percent") != cov_pct or hist[-1].get("repos_analyzed") != repos_n:
            hist.append(
                {
                    "at": _utc_now(now),
                    "repos_analyzed": repos_n,
                    "coverage_percent": cov_pct,
                    "covered_families": idx_doc.get("covered_families", 0),
                    "total_families": idx_doc.get("total_families", 0),
                }
            )
            _atomic_write_json(checkpoint_path(work_dir), cp)

    return {
        "ok": True,
        "added": added,
        "recovered_stale": recovered_stale,
        "newly_covered": newly_covered,
        "status_counts": _cluster_status_counts(state),
        "coverage_percent": idx_doc.get("coverage_percent", 0.0),
    }


def claim_batch(
    work_dir: Path,
    batch_size: Optional[int] = None,
    now_epoch: Optional[float] = None,
    ignore_budget: bool = False,
) -> Dict[str, Any]:
    work_dir = work_dir.resolve()
    now = now_epoch if now_epoch is not None else time.time()
    cp = load_checkpoint(work_dir)

    if cp is not None and not ignore_budget:
        binfo = budget_check(work_dir, now_epoch=now)
        if binfo.get("hard_deadline_reached") or binfo.get("soft_deadline_reached"):
            return {
                "ok": True,
                "stop_reason": "soft_deadline_reached" if binfo["soft_deadline_reached"] else "hard_deadline_reached",
                "budget": binfo,
                "claimed": [],
                "claimed_count": 0,
            }

    st_file = cluster_state_path(work_dir)
    if not st_file.is_file():
        raise FileNotFoundError(f"Cluster state not found: {st_file}; run 'cluster_queue.py sync' first.")
    state = json.loads(st_file.read_text(encoding="utf-8"))
    eff_batch = batch_size if batch_size is not None else int((cp or {}).get("batch_size", 5))
    max_attempts = int(state.get("max_attempts", 2))

    candidates = [
        c
        for c in state["clusters"].values()
        if c.get("status") == "pending"
        and int(c.get("attempts", 0)) < max_attempts
        and c.get("primary_bucket") != "covered"
    ]
    candidates.sort(key=lambda c: (-int(c.get("value_score", 0)), -int(c.get("repo_count", 0)), c["cluster_id"]))

    picked = candidates[: max(1, eff_batch)]
    claimed_items: List[Dict[str, Any]] = []
    for c in picked:
        c["status"] = "in_progress"
        c["attempts"] = int(c.get("attempts", 0)) + 1
        c["updated_at"] = _utc_now(now)
        c["updated_epoch"] = now
        c.setdefault("history", []).append({"event": "claimed", "attempt": c["attempts"], "at": _utc_now(now)})
        claimed_items.append(
            {
                "cluster_id": c["cluster_id"],
                "representative_name": c["representative_name"],
                "value_score": c["value_score"],
                "repo_count": c["repo_count"],
                "primary_bucket": c["primary_bucket"],
                "variant_triage": c["variant_triage"],
                "attempts": c["attempts"],
            }
        )

    state["updated_at"] = _utc_now(now)
    _atomic_write_json(st_file, state)
    return {
        "ok": True,
        "stop_reason": None if claimed_items else "no_pending_clusters",
        "claimed_count": len(claimed_items),
        "claimed": claimed_items,
        "status_counts": _cluster_status_counts(state),
    }


def complete_cluster(
    work_dir: Path,
    cluster_id: str,
    status: str,
    asset_id: Optional[str] = None,
    batch_id: Optional[str] = None,
    error: Optional[str] = None,
    now_epoch: Optional[float] = None,
) -> Dict[str, Any]:
    work_dir = work_dir.resolve()
    now = now_epoch if now_epoch is not None else time.time()
    st_file = cluster_state_path(work_dir)
    if not st_file.is_file():
        raise FileNotFoundError(f"Cluster state not found: {st_file}")
    state = json.loads(st_file.read_text(encoding="utf-8"))
    if cluster_id not in state["clusters"]:
        raise KeyError(f"Cluster id not found in cluster_state.json: {cluster_id}")

    entry = state["clusters"][cluster_id]
    max_attempts = int(state.get("max_attempts", 2))
    circuit_broken = False

    if status == "failed":
        if int(entry.get("attempts", 0)) >= max_attempts:
            entry["status"] = "rejected"
            entry["circuit_broken"] = True
            circuit_broken = True
        else:
            entry["status"] = "pending"
    elif status in CLUSTER_STATUSES:
        entry["status"] = status
        if status == "rejected":
            entry["circuit_broken"] = True
            circuit_broken = True
    else:
        raise ValueError(f"Invalid completion status: {status}")

    if asset_id:
        entry["asset_id"] = asset_id
    if batch_id:
        entry["batch_id"] = batch_id
    entry["last_error"] = error
    entry["updated_at"] = _utc_now(now)
    entry["updated_epoch"] = now
    entry.setdefault("history", []).append(
        {
            "event": f"complete:{status}",
            "final_status": entry["status"],
            "circuit_broken": circuit_broken,
            "error": error,
            "at": _utc_now(now),
        }
    )

    state["updated_at"] = _utc_now(now)
    _atomic_write_json(st_file, state)

    if status == "promoted":
        cp = load_checkpoint(work_dir)
        if cp is not None:
            cp["batches_completed"] = int(cp.get("batches_completed", 0)) + 1
            _atomic_write_json(checkpoint_path(work_dir), cp)

    return {
        "ok": True,
        "cluster_id": cluster_id,
        "status": entry["status"],
        "attempts": entry["attempts"],
        "circuit_broken": circuit_broken,
    }


def _extract_asm_function_snippet(
    repo_dir: Path,
    rel_file: str,
    start_line: int,
    symbol: str,
    max_lines: int = 120,
) -> str:
    fpath = repo_dir / rel_file
    if not fpath.is_file():
        return ""
    lines = fpath.read_text(encoding="utf-8", errors="ignore").splitlines()
    if not lines:
        return ""
    idx = max(0, (start_line - 1) if start_line > 0 else 0)
    # Search around start_line for TEXT directive if needed
    short_sym = symbol.split(".")[-1].lstrip("·")
    for k in range(max(0, idx - 3), min(len(lines), idx + 4)):
        if lines[k].lstrip().startswith("TEXT ") and short_sym in lines[k]:
            idx = k
            break
    out: List[str] = []
    for k in range(idx, min(len(lines), idx + max_lines)):
        if k > idx and lines[k].lstrip().startswith(("TEXT ", "GLOBL ")):
            break
        out.append(lines[k])
    return "\n".join(out)


def _trim_lines(text: str, max_lines: int) -> str:
    lines = text.splitlines()
    if len(lines) <= max_lines:
        return text
    return "\n".join(lines[:max_lines]) + "\n// ...(truncated)..."


GIT_SIGNAL_RULES: List[Tuple[str, int, re.Pattern[str]]] = [
    (
        "revert_or_negative",
        40,
        re.compile(
            r"\b(?:revert|rollback|regress(?:ion)?|slower|disable\s+(?:simd|neon|sve|asm)|fallback\s+to\s+scalar)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "bugfix_or_hazard",
        30,
        re.compile(
            r"\b(?:fix(?:ed|es)?|bug|crash|segfault|sigsegv|fault|oob|out[- ]of[- ]bounds|overrun|over[- ]?read|"
            r"unalign(?:ed)?|align(?:ment)?|overflow|underflow|truncat(?:e|ion)|corrupt|abi0?|nosplit|clobber|guard[- ]?page)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "perf_evolution",
        25,
        re.compile(
            r"\b(?:perf|optimiz(?:e|ation)|speed(?:up)?|faster|unroll|bench(?:stat|mark)?|throughput|"
            r"neon|asimd|sve2?|dotprod|pmull|crc32|eor3|sha3|vectoriz|simd|pipelin|prefetch|register)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "initial_port",
        15,
        re.compile(
            r"(?:add|port|implement|initial).*(?:arm64|aarch64|neon|sve)|(?:arm64|aarch64).*(?:asm|assembly|impl)",
            re.IGNORECASE,
        ),
    ),
]

GIT_TRAILER_RE = re.compile(
    r"^\s*(?:Signed-off-by|Co-authored-by|Reviewed-by|Acked-by|Change-Id)\s*:.*$",
    re.IGNORECASE | re.MULTILINE,
)
ANGLE_EMAIL_RE = re.compile(r"<[^>\s]*@[^>\s]*>")
PLAIN_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)


def _scrub_git_text(text: str) -> str:
    cleaned = GIT_TRAILER_RE.sub("", text or "")
    cleaned = ANGLE_EMAIL_RE.sub("", cleaned)
    cleaned = PLAIN_EMAIL_RE.sub("", cleaned)
    cleaned = URL_RE.sub("", cleaned)
    cleaned = re.sub(r"[ \t]+\n", "\n", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def _extract_git_insights(
    repo_dir: Path,
    arm64_rel_files: List[str],
    amd64_rel_files: List[str],
    max_commits_scan: int = 15,
    max_keep: int = 6,
    max_total_chars: int = 4000,
) -> Dict[str, Any]:
    if not (repo_dir / ".git").exists():
        return {
            "available": False,
            "reason": "no_git_history",
            "signals_detected": [],
            "has_revert_warning": False,
            "highlights": [],
        }

    target_files: List[str] = []
    arm64_set = {f for f in arm64_rel_files if f}
    for rel in [*arm64_rel_files, *amd64_rel_files]:
        if rel and rel not in target_files:
            target_files.append(rel)
        if len(target_files) >= 3:
            break

    if not target_files:
        return {
            "available": False,
            "reason": "no_target_asm_files",
            "signals_detected": [],
            "has_revert_warning": False,
            "highlights": [],
        }

    commits_by_sha: Dict[str, Dict[str, Any]] = {}
    for rel_file in target_files:
        cmd = [
            "git",
            "-C",
            str(repo_dir),
            "log",
            "-n",
            str(max(1, max_commits_scan)),
            "--no-merges",
            "--follow",
            "--date=short",
            "--format=%H%x1f%ad%x1f%s%x1f%b%x1e",
            "--",
            rel_file,
        ]
        try:
            proc = subprocess.run(
                cmd,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                check=False,
                timeout=10,
            )
        except Exception:
            continue
        if proc.returncode != 0 or not proc.stdout:
            continue

        for rec in proc.stdout.split("\x1e"):
            rec = rec.strip("\r\n ")
            if not rec:
                continue
            parts = rec.split("\x1f")
            if len(parts) < 3:
                continue
            sha = parts[0].strip()
            cdate = parts[1].strip()
            subj = _scrub_git_text(parts[2])
            body = _scrub_git_text(parts[3]) if len(parts) > 3 else ""
            if not sha:
                continue
            existing = commits_by_sha.get(sha)
            if existing is None:
                commits_by_sha[sha] = {
                    "sha": sha,
                    "date": cdate,
                    "subject": subj,
                    "body": body,
                    "files": [rel_file],
                    "touches_arm64": rel_file in arm64_set,
                }
            else:
                if rel_file not in existing["files"]:
                    existing["files"].append(rel_file)
                if rel_file in arm64_set:
                    existing["touches_arm64"] = True

    if not commits_by_sha:
        return {
            "available": False,
            "reason": "no_git_commits",
            "signals_detected": [],
            "has_revert_warning": False,
            "highlights": [],
        }

    scored_signal: List[Dict[str, Any]] = []
    unmatched: List[Dict[str, Any]] = []
    for c in commits_by_sha.values():
        blob = f"{c['subject']}\n{c['body']}"
        cats: List[str] = []
        score = 10 if c["touches_arm64"] else 0
        for cname, weight, pat in GIT_SIGNAL_RULES:
            if pat.search(blob):
                cats.append(cname)
                score += weight
        c["categories"] = cats
        c["score"] = score
        if cats:
            scored_signal.append(c)
        else:
            unmatched.append(c)

    if scored_signal:
        scored_signal.sort(key=lambda x: (x["score"], x["date"]), reverse=True)
        selected = scored_signal[:max_keep]
    else:
        unmatched.sort(key=lambda x: x["date"], reverse=True)
        selected = [unmatched[0]] + ([unmatched[-1]] if len(unmatched) > 1 else [])

    diff_budget = 2
    highlights: List[Dict[str, Any]] = []
    all_cats = set()
    for c in selected:
        all_cats.update(c["categories"])
        body_excerpt = c["body"]
        if len(body_excerpt) > 300:
            body_excerpt = body_excerpt[:297] + "..."
        item: Dict[str, Any] = {
            "date": c["date"],
            "categories": c["categories"],
            "files": c["files"],
            "subject": c["subject"],
            "body_excerpt": body_excerpt,
        }
        if diff_budget > 0 and (set(c["categories"]) & {"bugfix_or_hazard", "revert_or_negative"}):
            primary_file = c["files"][0]
            try:
                sproc = subprocess.run(
                    [
                        "git",
                        "-C",
                        str(repo_dir),
                        "show",
                        "--no-color",
                        "--format=",
                        "--unified=2",
                        c["sha"],
                        "--",
                        primary_file,
                    ],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=10,
                )
                if sproc.returncode == 0 and sproc.stdout.strip():
                    scrubbed_diff = _scrub_git_text("\n".join(sproc.stdout.splitlines()[:25]))
                    if len(scrubbed_diff) > 800:
                        scrubbed_diff = scrubbed_diff[:797] + "..."
                    item["diff_excerpt"] = scrubbed_diff
                    diff_budget -= 1
            except Exception:
                pass
        highlights.append(item)

    while len(highlights) > 1 and len(json.dumps(highlights, ensure_ascii=False)) > max_total_chars:
        highlights.pop()
    if highlights and len(json.dumps(highlights, ensure_ascii=False)) > max_total_chars:
        highlights[0].pop("diff_excerpt", None)
        highlights[0]["body_excerpt"] = highlights[0]["body_excerpt"][:200]

    return {
        "available": True,
        "files_scanned": target_files,
        "commits_scanned": len(commits_by_sha),
        "signals_detected": sorted(all_cats),
        "has_revert_warning": "revert_or_negative" in all_cats,
        "highlights": highlights,
    }


def export_bundles(
    work_dir: Path,
    target_skill: Optional[Path] = None,
    cluster_ids: Optional[List[str]] = None,
    all_in_progress: bool = False,
    max_asm_lines: int = 120,
    max_go_lines: int = 120,
    include_git_insights: bool = True,
    max_git_commits: int = 15,
) -> Dict[str, Any]:
    work_dir = work_dir.resolve()
    idx_file = corpus_index_path(work_dir)
    if not idx_file.is_file():
        raise FileNotFoundError(f"Global corpus index not found: {idx_file}")
    idx_doc = json.loads(idx_file.read_text(encoding="utf-8"))
    by_cid = {c["cluster_id"]: c for c in (idx_doc.get("clusters") or [])}

    wanted: List[str] = list(cluster_ids or [])
    if all_in_progress:
        st_file = cluster_state_path(work_dir)
        if st_file.is_file():
            st_doc = json.loads(st_file.read_text(encoding="utf-8"))
            for cid, entry in sorted(st_doc.get("clusters", {}).items()):
                if entry.get("status") == "in_progress" and cid not in wanted:
                    wanted.append(cid)
    if not wanted:
        raise ValueError("Provide --cluster-id or --all-in-progress with active in_progress clusters")

    bm = batch_queue.load_manifest(work_dir)
    repo_by_slug = {r["slug"]: r for r in bm.get("repos", [])}

    prim_index: Dict[str, List[str]] = {}
    op_catalog: List[Dict[str, str]] = []
    if target_skill is not None:
        reg_mod = target_bridge.import_asset_registry(target_skill)
        reg = reg_mod.load_registry(target_bridge.target_assets_dir(target_skill))
        for pid, pdoc in sorted((reg.get("atoms", {}).get("primitives") or {}).items()):
            prim_index[pid] = [fn["name"] for fn in (pdoc.get("functions") or []) if isinstance(fn, dict) and fn.get("name")]
        for oid, odoc in sorted((reg.get("operators") or {}).items()):
            op_catalog.append(
                {
                    "id": oid,
                    "family": odoc.get("family", ""),
                    "domain": odoc.get("domain", ""),
                    "go_sig": odoc.get("go_sig") or "",
                }
            )

    bundles_dir = work_dir / "bundles"
    bundles_dir.mkdir(parents=True, exist_ok=True)
    exported: List[Dict[str, Any]] = []

    for cid in wanted:
        c = by_cid.get(cid)
        if c is None:
            raise KeyError(f"Cluster id not found in global_corpus_index.json: {cid}")
        enriched_exemplars: List[Dict[str, Any]] = []
        for ex in (c.get("exemplars") or [])[:2]:
            slug = ex["repo_slug"]
            rinfo = repo_by_slug.get(slug, {})
            rpath = Path(rinfo["path"]).resolve() if rinfo.get("path") else None
            amd_snips: List[Dict[str, str]] = []
            arm_snips: List[Dict[str, str]] = []

            amd_files = ex.get("amd64_files") or []
            arm_files = ex.get("arm64_files") or []
            if not amd_files and not arm_files:
                pd_path = work_dir / "scans" / slug / "pair_diff.json"
                if pd_path.is_file():
                    pd_doc = json.loads(pd_path.read_text(encoding="utf-8"))
                    for pfam in pd_doc.get("families") or []:
                        if pfam.get("family_name") == ex.get("family_name") and pfam.get("pkg_rel") == ex.get("pkg_rel"):
                            amd_files = pfam.get("amd64") or []
                            arm_files = pfam.get("arm64") or []
                            break

            if rpath and rpath.is_dir():
                for af in amd_files[:2]:
                    snip = _extract_asm_function_snippet(
                        rpath, af.get("file", ""), int(af.get("line", 0)), af.get("symbol", ""), max_asm_lines
                    )
                    amd_snips.append({"symbol": af.get("symbol", ""), "file": af.get("file", ""), "asm": snip})
                for af in arm_files[:2]:
                    snip = _extract_asm_function_snippet(
                        rpath, af.get("file", ""), int(af.get("line", 0)), af.get("symbol", ""), max_asm_lines
                    )
                    arm_snips.append({"symbol": af.get("symbol", ""), "file": af.get("file", ""), "asm": snip})

            fallback_src = ""
            fb = ex.get("pure_go_fallback")
            if fb and rpath and rpath.is_dir():
                got = oracle_extractor.extract_pure_go_fallback(rpath, ex.get("pkg_rel", "."), fb.get("name", ""))
                if got and got.get("source"):
                    fallback_src = _trim_lines(got["source"], max_go_lines)

            arm64_rel = [af.get("file", "") for af in arm_files if af.get("file")]
            amd64_rel = [af.get("file", "") for af in amd_files if af.get("file")]
            if include_git_insights and rpath and rpath.is_dir():
                git_ins = _extract_git_insights(
                    rpath, arm64_rel, amd64_rel, max_commits_scan=max_git_commits
                )
            else:
                git_ins = {
                    "available": False,
                    "reason": "disabled" if not include_git_insights else "missing_repo_dir",
                    "signals_detected": [],
                    "has_revert_warning": False,
                    "highlights": [],
                }

            enriched_exemplars.append(
                {
                    "repo_slug": slug,
                    "repo_name": rinfo.get("name", slug),
                    "go_module": rinfo.get("go_module", ""),
                    "pkg_rel": ex.get("pkg_rel", "."),
                    "family_name": ex.get("family_name", ""),
                    "go_sig": ex.get("go_sig", ""),
                    "is_dual_arch": ex.get("is_dual_arch", False),
                    "amd64_snippets": amd_snips,
                    "arm64_snippets": arm_snips,
                    "pure_go_fallback": {**(fb or {}), "source": fallback_src} if fb else None,
                    "idiom_pairs": ex.get("idiom_pairs") or [],
                    "git_insights": git_ins,
                }
            )

        rep_words = {w for w in re.split(r"[^a-z0-9]+", c.get("representative_name", "").lower()) if len(w) >= 3}
        matched_op = c.get("matched_operator")
        neighbors = [
            op
            for op in op_catalog
            if op["id"] == matched_op or any(w in op["id"] for w in rep_words)
        ][:20]

        all_sig_set = set()
        hazard_count = 0
        perf_count = 0
        for ex_item in enriched_exemplars:
            gi = ex_item["git_insights"]
            all_sig_set.update(gi.get("signals_detected") or [])
            for hl in gi.get("highlights") or []:
                cats = hl.get("categories") or []
                if "bugfix_or_hazard" in cats:
                    hazard_count += 1
                if "perf_evolution" in cats:
                    perf_count += 1
        git_summary = {
            "available": any(ex_item["git_insights"].get("available") for ex_item in enriched_exemplars),
            "signals_detected": sorted(all_sig_set),
            "has_revert_warning": any(ex_item["git_insights"].get("has_revert_warning") for ex_item in enriched_exemplars),
            "hazard_count": hazard_count,
            "perf_evolution_count": perf_count,
        }

        bundle_doc = {
            "schema_version": 1,
            "cluster_id": cid,
            "representative_name": c.get("representative_name"),
            "primary_bucket": c.get("primary_bucket"),
            "matched_operator": matched_op,
            "value_score": c.get("value_score"),
            "repo_count": c.get("repo_count"),
            "amd64_isa_tags": c.get("amd64_isa_tags") or [],
            "arm64_isa_tags": c.get("arm64_isa_tags") or [],
            "amd64_idioms": c.get("amd64_idioms") or [],
            "arm64_idioms": c.get("arm64_idioms") or [],
            "intra_cluster_diff": c.get("intra_cluster_diff") or {},
            "git_signal_summary": git_summary,
            "exemplars": enriched_exemplars,
            "existing_primitives": prim_index,
            "neighbor_operators": neighbors,
        }
        out_path = bundles_dir / f"{cid}.json"
        _atomic_write_json(out_path, bundle_doc)
        exported.append({"cluster_id": cid, "bundle_path": str(out_path), "bytes": out_path.stat().st_size})

    return {"ok": True, "exported_count": len(exported), "bundles": exported}


def render_progress(work_dir: Path, target_skill: Optional[Path] = None) -> Dict[str, Any]:
    work_dir = work_dir.resolve()
    bm = batch_queue.load_manifest(work_dir)
    repo_counts = batch_queue.status_counts(bm)
    idx_file = corpus_index_path(work_dir)
    idx_doc = json.loads(idx_file.read_text(encoding="utf-8")) if idx_file.is_file() else {}
    st_file = cluster_state_path(work_dir)
    st_doc = json.loads(st_file.read_text(encoding="utf-8")) if st_file.is_file() else {"clusters": {}}
    cluster_counts = _cluster_status_counts(st_doc)
    binfo = budget_check(work_dir)

    reg_stats: Dict[str, Any] = {}
    if target_skill is not None:
        val = target_bridge.run_asset_validate(target_skill, strict=True)
        reg_stats = val.get("stats") or {}

    promoted_list = sorted(
        (c for c in st_doc.get("clusters", {}).values() if c.get("status") == "promoted"),
        key=lambda x: x["cluster_id"],
    )
    rejected_list = sorted(
        (c for c in st_doc.get("clusters", {}).values() if c.get("status") == "rejected"),
        key=lambda x: x["cluster_id"],
    )

    total_clusters = len(st_doc.get("clusters", {}))
    done_clusters = sum(cluster_counts.get(s, 0) for s in ("promoted", "rejected", "skipped", "covered"))
    pct = round(100.0 * done_clusters / total_clusters, 2) if total_clusters else 0.0

    lines: List[str] = [
        "# 资产沉淀长程任务进度看板",
        "",
        f"> 更新时间：{_utc_now()}",
        "",
        "## 1. 总体进度与时间预算",
        "",
        "| 维度 | 当前状态 |",
        "| --- | --- |",
        f"| 本地仓库队列（总计 {len(bm.get('repos', []))}） | scanned={repo_counts.get('scanned', 0)}, pending={repo_counts.get('pending', 0)}, skipped={repo_counts.get('skipped', 0)}, failed={repo_counts.get('failed', 0)} |",
        f"| 语义簇状态（总计 {total_clusters}，完成 {pct}%） | promoted={cluster_counts.get('promoted', 0)}, covered={cluster_counts.get('covered', 0)}, pending={cluster_counts.get('pending', 0)}, in_progress={cluster_counts.get('in_progress', 0)}, rejected={cluster_counts.get('rejected', 0)} |",
        f"| 当前算法族覆盖率 | {idx_doc.get('coverage_percent', 0.0)}% ({idx_doc.get('covered_families', 0)} / {idx_doc.get('total_families', 0)}) |",
    ]
    if binfo.get("configured"):
        el_h = round(binfo["elapsed_seconds"] / 3600.0, 2)
        rem_h = round(binfo["remaining_to_soft_seconds"] / 3600.0, 2)
        lines.append(
            f"| 运行时间预算 | 已耗时 {el_h}h，距软截止剩余 {rem_h}h（soft_reached={binfo['soft_deadline_reached']}） |"
        )
    if reg_stats:
        lines.append(
            f"| 目标三库规模 | kernels={reg_stats.get('kernels', 0)}, skeletons={reg_stats.get('skeletons', 0)}, primitives={reg_stats.get('primitives', 0)}, isa_rows={reg_stats.get('isa_mapping_rows', 0)} |"
        )

    lines.extend(["", "## 2. 已沉淀簇与熔断失败簇", ""])
    lines.append(f"- 本轮累计合入簇（{len(promoted_list)}）：" + (", ".join(f"`{c['cluster_id']}`" for c in promoted_list) or "无"))
    lines.append(f"- 达到重试上限熔断簇（{len(rejected_list)}）：" + (", ".join(f"`{c['cluster_id']}`" for c in rejected_list) or "无"))
    lines.append("")

    rep_path = work_dir / "reports" / "PROGRESS.md"
    _atomic_write_text(rep_path, "\n".join(lines))

    return {
        "ok": True,
        "progress_file": str(rep_path),
        "repo_status_counts": repo_counts,
        "cluster_status_counts": cluster_counts,
        "coverage_percent": idx_doc.get("coverage_percent", 0.0),
        "completion_percent": pct,
        "budget": binfo,
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Cluster queue state machine, 12-hour budget tracker, and bundle exporter."
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_bi = sub.add_parser("budget-init", help="Initialize or resume run_checkpoint.json wall-clock budget")
    p_bi.add_argument("--work-dir", type=Path, required=True)
    p_bi.add_argument("--max-hours", type=float, default=12.0)
    p_bi.add_argument("--soft-margin-minutes", type=float, default=20.0)
    p_bi.add_argument("--max-attempts", type=int, default=2)
    p_bi.add_argument("--batch-size", type=int, default=5)
    p_bi.add_argument("--stale-minutes", type=float, default=45.0)
    p_bi.add_argument("--resume", action="store_true")

    p_bc = sub.add_parser("budget-check", help="Check remaining wall-clock budget")
    p_bc.add_argument("--work-dir", type=Path, required=True)
    p_bc.add_argument("--now-epoch", type=float)

    p_sync = sub.add_parser("sync", help="Sync global_corpus_index.json into persistent cluster_state.json")
    p_sync.add_argument("--work-dir", type=Path, required=True)
    p_sync.add_argument("--max-attempts", type=int)
    p_sync.add_argument("--stale-minutes", type=float)
    p_sync.add_argument("--now-epoch", type=float)

    p_cl = sub.add_parser("claim", help="Claim top-priority pending clusters respecting budget and retries")
    p_cl.add_argument("--work-dir", type=Path, required=True)
    p_cl.add_argument("--batch-size", type=int)
    p_cl.add_argument("--now-epoch", type=float)
    p_cl.add_argument("--ignore-budget", action="store_true")

    p_cp = sub.add_parser("complete", help="Mark a claimed cluster completed or apply failure circuit breaker")
    p_cp.add_argument("--work-dir", type=Path, required=True)
    p_cp.add_argument("--cluster-id", required=True)
    p_cp.add_argument("--status", required=True, choices=(*CLUSTER_STATUSES, "failed"))
    p_cp.add_argument("--asset-id")
    p_cp.add_argument("--batch-id")
    p_cp.add_argument("--error")
    p_cp.add_argument("--now-epoch", type=float)

    p_ex = sub.add_parser("export-bundle", help="Export slim cluster_bundle.json files for worker subagents")
    p_ex.add_argument("--work-dir", type=Path, required=True)
    p_ex.add_argument("--target-skill", type=Path)
    p_ex.add_argument("--cluster-id", action="append", default=[])
    p_ex.add_argument("--all-in-progress", action="store_true")
    p_ex.add_argument("--max-asm-lines", type=int, default=120)
    p_ex.add_argument("--max-go-lines", type=int, default=120)
    p_ex.add_argument("--no-git-insights", action="store_true", help="Skip targeted git commit log extraction")
    p_ex.add_argument("--max-git-commits", type=int, default=15, help="Max commits to inspect per target asm file")

    p_pr = sub.add_parser("progress", help="Render rolling reports/PROGRESS.md dashboard")
    p_pr.add_argument("--work-dir", type=Path, required=True)
    p_pr.add_argument("--target-skill", type=Path)

    args = parser.parse_args()
    try:
        if args.cmd == "budget-init":
            res = budget_init(
                work_dir=args.work_dir,
                max_hours=args.max_hours,
                soft_margin_minutes=args.soft_margin_minutes,
                max_attempts=args.max_attempts,
                batch_size=args.batch_size,
                stale_minutes=args.stale_minutes,
                resume=args.resume,
            )
            print(json.dumps(res, indent=2, ensure_ascii=False))
            return 0
        if args.cmd == "budget-check":
            res = budget_check(args.work_dir, now_epoch=args.now_epoch)
            print(json.dumps(res, indent=2, ensure_ascii=False))
            return 0
        if args.cmd == "sync":
            res = sync_clusters(
                args.work_dir,
                max_attempts=args.max_attempts,
                stale_minutes=args.stale_minutes,
                now_epoch=args.now_epoch,
            )
            print(json.dumps(res, indent=2, ensure_ascii=False))
            return 0
        if args.cmd == "claim":
            res = claim_batch(
                args.work_dir,
                batch_size=args.batch_size,
                now_epoch=args.now_epoch,
                ignore_budget=args.ignore_budget,
            )
            print(json.dumps(res, indent=2, ensure_ascii=False))
            return 0
        if args.cmd == "complete":
            res = complete_cluster(
                args.work_dir,
                cluster_id=args.cluster_id,
                status=args.status,
                asset_id=args.asset_id,
                batch_id=args.batch_id,
                error=args.error,
                now_epoch=args.now_epoch,
            )
            print(json.dumps(res, indent=2, ensure_ascii=False))
            return 0
        if args.cmd == "export-bundle":
            target = target_bridge.resolve_target_skill(args.target_skill) if args.target_skill else None
            if target is None:
                try:
                    target = target_bridge.resolve_target_skill(None)
                except Exception:
                    target = None
            res = export_bundles(
                args.work_dir,
                target_skill=target,
                cluster_ids=args.cluster_id or None,
                all_in_progress=bool(args.all_in_progress),
                max_asm_lines=args.max_asm_lines,
                max_go_lines=args.max_go_lines,
                include_git_insights=not args.no_git_insights,
                max_git_commits=args.max_git_commits,
            )
            print(json.dumps(res, indent=2, ensure_ascii=False))
            return 0
        if args.cmd == "progress":
            target = target_bridge.resolve_target_skill(args.target_skill) if args.target_skill else None
            if target is None:
                try:
                    target = target_bridge.resolve_target_skill(None)
                except Exception:
                    target = None
            res = render_progress(args.work_dir, target_skill=target)
            print(json.dumps(res, indent=2, ensure_ascii=False))
            return 0
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
