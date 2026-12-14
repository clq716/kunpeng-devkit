#!/usr/bin/env python3
"""Dual-build differential gate: asm-enabled build vs pure-Go fallback build.

Runs the same command twice in the project tree, once with the candidate build
tags and once with the baseline (negative) tags, then compares:

* exit codes: both runs must succeed (round-trip / functional correctness);
* quality metrics extracted from the output with `--metric NAME=REGEX`
  (compressed size, ratio, throughput ...): the candidate must not regress
  beyond `--max-regression-pct`;
* optionally the whole normalized output must be identical
  (`--require-identical`, off by default because a faster kernel is allowed to
  produce a different but valid stream).

Stdlib only, non-interactive, Python 3.9+. Exit codes: 0 pass, 2 gate failure,
1 usage or environment error.
"""
from __future__ import annotations

import argparse
import contextlib
from datetime import datetime
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional, Tuple

SCHEMA_VERSION = 1
DEFAULT_BASELINE_TAGS = "noasmtest"
DEFAULT_MAX_REGRESSION_PCT = 0.5
DEFAULT_TIMEOUT_S = 1800
AGGREGATORS = ("sum", "mean", "first", "last")


def _now_iso() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _resolve_go(explicit: Optional[str]) -> str:
    cand = explicit or "go"
    resolved = shutil.which(cand)
    if not resolved:
        raise ValueError(f"Go toolchain not found: {cand} (pass --go <absolute path>)")
    return resolved


def _go_version(go_bin: str) -> str:
    try:
        out = subprocess.run([go_bin, "version"], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError(f"cannot run `{go_bin} version`: {exc}") from exc
    if out.returncode != 0:
        raise ValueError(f"`{go_bin} version` failed: {(out.stderr or out.stdout).strip()[:300]}")
    return (out.stdout or "").strip()


def _parse_metric(raw: str) -> Tuple[str, "re.Pattern[str]"]:
    if "=" not in raw:
        raise ValueError(f"--metric expects NAME=REGEX, got {raw!r}")
    name, pattern = raw.split("=", 1)
    name = name.strip()
    if not name or not pattern.strip():
        raise ValueError(f"--metric expects NAME=REGEX, got {raw!r}")
    try:
        compiled = re.compile(pattern)
    except re.error as exc:
        raise ValueError(f"--metric {name}: invalid regex {pattern!r}: {exc}") from exc
    if compiled.groups < 1:
        raise ValueError(f"--metric {name}: regex must contain one capture group (or a named group `value`)")
    return name, compiled


def _aggregate(values: List[float], how: str) -> Optional[float]:
    if not values:
        return None
    if how == "sum":
        return float(sum(values))
    if how == "mean":
        return float(sum(values) / len(values))
    if how == "first":
        return float(values[0])
    return float(values[-1])


def _extract(text: str, pattern: "re.Pattern[str]") -> List[float]:
    values: List[float] = []
    for m in pattern.finditer(text):
        raw = m.group("value") if "value" in (pattern.groupindex or {}) else m.group(1)
        if raw is None:
            continue
        try:
            values.append(float(raw))
        except ValueError:
            continue
    return values


def _normalize(text: str) -> str:
    lines = [ln.rstrip() for ln in text.splitlines()]
    return "\n".join(ln for ln in lines if ln.strip())


_GOFLAGS_TOKEN_RE = re.compile(r"[^\s'\"]+(?:'[^']*'|\"[^\"]*\")*|'[^']*'|\"[^\"]*\"")


def _build_goflags(existing: str, tags: str) -> str:
    """Drop every -tags/--tags form from GOFLAGS and append this run's own -tags.

    Tokens are kept verbatim (quotes included) so unrelated flags such as
    `-ldflags='-s -w'` survive; the value token of `-tags old` is dropped with it.

    ponytail: 未闭合引号退化为按空白切分；这种 GOFLAGS go 自身也解析不了，不为其加状态机。
    """
    kept: List[str] = []
    drop_next = False
    for tok in _GOFLAGS_TOKEN_RE.findall(existing or ""):
        if drop_next:
            drop_next = False
            continue
        if tok in ("-tags", "--tags"):
            drop_next = True
            continue
        if tok.startswith(("-tags=", "--tags=")):
            continue
        kept.append(tok)
    if tags:
        kept.append(f"-tags={tags}")
    return " ".join(kept)


def _run_once(
    cmd: str,
    project_root: Path,
    go_bin: str,
    tags: str,
    timeout_s: int,
    log_path: Optional[Path],
) -> Dict[str, Any]:
    env = dict(os.environ)
    env["GOFLAGS"] = _build_goflags(env.get("GOFLAGS") or "", tags)
    env["GO"] = go_bin
    started = time.time()
    timed_out = False
    with subprocess.Popen(
        cmd,
        shell=True,
        cwd=str(project_root),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
        text=True,
    ) as proc:
        try:
            out, err = proc.communicate(timeout=timeout_s)
            rc = proc.returncode
        except subprocess.TimeoutExpired:
            # shell=True only wraps the command: kill the whole process group.
            timed_out = True
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            out, err = proc.communicate()
            rc = 124
    elapsed = round(time.time() - started, 3)
    combined = (out or "") + ("\n" + err if err else "")
    if log_path is not None:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text(combined, encoding="utf-8")
    return {
        "tags": tags,
        "exit_code": rc,
        "timed_out": timed_out,
        "elapsed_s": elapsed,
        "log": str(log_path) if log_path else "",
        "output": combined,
    }


def main() -> int:
    ap = argparse.ArgumentParser(
        description=(
            "Run one command under the candidate build tags and under the baseline "
            "(pure-Go fallback) tags, then gate on exit codes and quality metrics."
        )
    )
    ap.add_argument("--project-root", required=True, type=Path, help="Project tree the command runs in")
    ap.add_argument("--work-dir", type=Path, help="Task work dir; logs and the default receipt go under it")
    ap.add_argument("--go", help="Go binary (default: `go` from PATH)")
    ap.add_argument("--cmd", required=True, help="Shell command run in --project-root, e.g. 'go test ./pkg -run X -count=1'")
    ap.add_argument("--candidate-tags", default="", help="Extra build tags for the candidate run (default: none)")
    ap.add_argument("--baseline-tags", default=DEFAULT_BASELINE_TAGS, help=f"Build tags for the pure-Go baseline run (default: {DEFAULT_BASELINE_TAGS})")
    ap.add_argument("--metric", action="append", default=[], metavar="NAME=REGEX", help="Quality metric extracted from the output; regex needs one capture group (repeatable)")
    ap.add_argument("--metric-agg", default="sum", choices=AGGREGATORS, help="How multiple matches of one metric are combined (default: sum)")
    ap.add_argument("--higher-is-better", action="append", default=[], metavar="NAME", help="Metric where a larger value is better (default: lower is better)")
    ap.add_argument("--max-regression-pct", type=float, default=DEFAULT_MAX_REGRESSION_PCT, help=f"Largest tolerated candidate regression per metric (default: {DEFAULT_MAX_REGRESSION_PCT})")
    ap.add_argument("--require-identical", action="store_true", help="Also require byte-identical normalized output between the two runs")
    ap.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT_S, help=f"Per-run timeout in seconds (default: {DEFAULT_TIMEOUT_S})")
    ap.add_argument("--output", type=Path, help="Receipt path (default: <work-dir>/reports/dual_build_diff.json)")
    ap.add_argument("--json", action="store_true", help="Print the receipt JSON to stdout instead of the summary")
    args = ap.parse_args()

    project_root = args.project_root.resolve()
    if not project_root.is_dir():
        print(f"go_dual_build_diff: ERROR: --project-root is not a directory: {project_root}", file=sys.stderr)
        return 1
    if not args.cmd.strip():
        print("go_dual_build_diff: ERROR: --cmd must not be empty", file=sys.stderr)
        return 1
    try:
        go_bin = _resolve_go(args.go)
        go_version = _go_version(go_bin)
        metrics = [_parse_metric(raw) for raw in args.metric]
    except ValueError as exc:
        print(f"go_dual_build_diff: ERROR: {exc}", file=sys.stderr)
        return 1
    unknown = sorted(set(args.higher_is_better) - {name for name, _ in metrics})
    if unknown:
        print(f"go_dual_build_diff: ERROR: --higher-is-better names unknown metric(s): {', '.join(unknown)}", file=sys.stderr)
        return 1

    out_path = args.output
    if out_path is None and args.work_dir is not None:
        out_path = args.work_dir / "reports" / "dual_build_diff.json"
    log_dir = (args.work_dir / "logs") if args.work_dir is not None else None

    runs: Dict[str, Dict[str, Any]] = {}
    for label, tags in (("candidate", args.candidate_tags), ("baseline", args.baseline_tags)):
        log_path = (log_dir / f"dual_build_diff_{label}.log") if log_dir is not None else None
        runs[label] = _run_once(args.cmd, project_root, go_bin, tags, args.timeout, log_path)

    failures: List[str] = []
    for label in ("candidate", "baseline"):
        run = runs[label]
        if run["timed_out"]:
            failures.append(f"{label} run timed out after {args.timeout}s")
        elif run["exit_code"] != 0:
            failures.append(f"{label} run failed with exit code {run['exit_code']} (tags={run['tags'] or 'none'})")

    comparisons: List[Dict[str, Any]] = []
    for name, pattern in metrics:
        entry: Dict[str, Any] = {"name": name, "agg": args.metric_agg, "higher_is_better": name in args.higher_is_better}
        values: Dict[str, Optional[float]] = {}
        for label in ("candidate", "baseline"):
            values[label] = _aggregate(_extract(runs[label]["output"], pattern), args.metric_agg)
        entry["candidate"] = values["candidate"]
        entry["baseline"] = values["baseline"]
        if values["candidate"] is None or values["baseline"] is None:
            missing = [lbl for lbl in ("candidate", "baseline") if values[lbl] is None]
            entry["delta_pct"] = None
            entry["ok"] = False
            failures.append(f"metric {name}: no match in {' and '.join(missing)} run output")
        else:
            base, cand = values["baseline"], values["candidate"]
            higher = name in args.higher_is_better
            if base == 0:
                # 百分比容忍度在基线为 0 时无定义：退回绝对比较（零容差）。
                delta_pct: Optional[float] = None
                ok = cand >= base if higher else cand <= base
            else:
                delta_pct = (cand - base) / abs(base) * 100.0
                ok = delta_pct >= -args.max_regression_pct if higher else delta_pct <= args.max_regression_pct
            entry["delta_pct"] = None if delta_pct is None else round(delta_pct, 4)
            entry["ok"] = ok
            if not ok:
                direction = "higher" if higher else "lower"
                if delta_pct is None:
                    failures.append(
                        f"metric {name}: candidate {cand:g} vs baseline {base:g}; "
                        f"baseline is 0 so the percentage tolerance is undefined ({direction} is better)"
                    )
                else:
                    failures.append(
                        f"metric {name}: candidate {cand:g} vs baseline {base:g} is {delta_pct:+.4f}% "
                        f"(tolerated {args.max_regression_pct:g}%, {direction} is better)"
                    )
        comparisons.append(entry)

    identical: Optional[bool] = None
    if args.require_identical:
        identical = _normalize(runs["candidate"]["output"]) == _normalize(runs["baseline"]["output"])
        if not identical:
            failures.append("normalized output differs between candidate and baseline (--require-identical)")

    receipt = {
        "schema_version": SCHEMA_VERSION,
        "generated_at": _now_iso(),
        "project_root": str(project_root),
        "go": go_version,
        "cmd": args.cmd,
        "candidate_tags": args.candidate_tags,
        "baseline_tags": args.baseline_tags,
        "max_regression_pct": args.max_regression_pct,
        "require_identical": bool(args.require_identical),
        "runs": {
            label: {
                "tags": run["tags"],
                "exit_code": run["exit_code"],
                "timed_out": run["timed_out"],
                "elapsed_s": run["elapsed_s"],
                "log": run["log"],
            }
            for label, run in runs.items()
        },
        "comparisons": comparisons,
        "identical_output": identical,
        "passed": not failures,
        "failures": failures,
    }

    if out_path is not None:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(receipt, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    if args.json:
        print(json.dumps(receipt, ensure_ascii=False, indent=2))
    else:
        print("=== Dual-Build Differential ===")
        print(f"cmd      : {args.cmd}")
        print(f"candidate: tags={args.candidate_tags or 'none'} exit={runs['candidate']['exit_code']} {runs['candidate']['elapsed_s']}s")
        print(f"baseline : tags={args.baseline_tags or 'none'} exit={runs['baseline']['exit_code']} {runs['baseline']['elapsed_s']}s")
        for comp in comparisons:
            verdict = "ok" if comp["ok"] else "FAIL"
            delta = "n/a" if comp["delta_pct"] is None else f"{comp['delta_pct']:+.4f}%"
            print(f"metric   : {comp['name']} candidate={comp['candidate']} baseline={comp['baseline']} delta={delta} [{verdict}]")
        if identical is not None:
            print(f"identical: {identical}")
        if out_path is not None:
            print(f"receipt  : {out_path}")
        print("result   : PASS" if receipt["passed"] else "result   : FAIL")
        for item in failures:
            print(f"  - {item}")

    return 0 if receipt["passed"] else 2


if __name__ == "__main__":
    sys.exit(main())
