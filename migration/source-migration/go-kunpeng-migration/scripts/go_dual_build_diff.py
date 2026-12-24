#!/usr/bin/env python3
"""双构建语义与质量差分门禁：对比汇编启用构建与纯 Go 回退构建。

在目标工程内分别用候选构建标签和纯 Go 基线标签执行同一条命令，检查：
- 双方退出码均为 0（功能与往返语义正确）；
- 通过 `--metric NAME=REGEX` 提取的质量指标未退化超过 `--max-regression-pct`；
- 可选通过 `--require-identical` 要求规范化输出逐字节一致（默认关闭，允许更快的内核产出不同但等价的码流）。

纯标准库、非交互、Python 3.9+。退出码：0 通过，2 门禁不通过，1 参数或环境错误。
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional, Tuple

sys.dont_write_bytecode = True
_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

from script_common import (  # noqa: E402
    build_project_go_env,
    classify_go_infra_error,
    now_iso,
    prepend_go_to_path,
    run_process_group,
)

SCHEMA_VERSION = 1
DEFAULT_BASELINE_TAGS = "noasmtest"
DEFAULT_MAX_REGRESSION_PCT = 0.5
DEFAULT_TIMEOUT_S = 1800
AGGREGATORS = ("sum", "mean", "first", "last")

_GOFLAGS_TOKEN_RE = re.compile(r"[^\s'\"]+(?:'[^']*'|\"[^\"]*\")*|'[^']*'|\"[^\"]*\"")


def _now_iso() -> str:
    """返回本地时间戳字符串，复用公共实现。"""
    return now_iso()


def _resolve_go(explicit: Optional[str]) -> str:
    """解析用于差分执行的 Go 可执行文件路径，找不到时抛出 ValueError。"""
    cand = explicit or "go"
    resolved = shutil.which(cand)
    if not resolved:
        raise ValueError(f"Go toolchain not found: {cand} (pass --go <absolute path>)")
    return resolved


def _go_version(go_bin: str) -> str:
    """探测 `go version` 输出用于写入差分回执，失败时带上错误片段抛 ValueError。"""
    try:
        out = subprocess.run([go_bin, "version"], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError(f"cannot run `{go_bin} version`: {exc}") from exc
    if out.returncode != 0:
        raise ValueError(f"`{go_bin} version` failed: {(out.stderr or out.stdout).strip()[:300]}")
    return (out.stdout or "").strip()


def _parse_metric(raw: str) -> Tuple[str, "re.Pattern[str]"]:
    """解析 `NAME=REGEX` 指标规格，要求正则合法且至少包含一个捕获组。"""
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
    """按 sum / mean / first / last 方式聚合同一指标的多次命中数值。"""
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
    """从命令输出中提取正则命中的浮点指标序列（优先使用命名捕获组 `value`）。"""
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
    """剔除空白行和行尾空白，用于 `--require-identical` 的规范化输出比对。"""
    lines = [ln.rstrip() for ln in text.splitlines()]
    return "\n".join(ln for ln in lines if ln.strip())


def _build_goflags(existing: str, tags: str) -> str:
    """移除既有 GOFLAGS 中的全部 `-tags/--tags` 选项并按需追加本轮 `-tags=<tags>`。

    保留引号及其他无关参数（如 `-ldflags='-s -w'`）。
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
    work_dir: Optional[Path] = None,
    preflight: Optional[Path] = None,
) -> Dict[str, Any]:
    """在指定构建标签下执行一次差分命令，超时时强杀整组并按宽限期回收管道。"""
    if work_dir is not None:
        env, _ = build_project_go_env(work_dir, preflight=preflight)
    else:
        env = dict(os.environ)
        env["GOTOOLCHAIN"] = "local"
    env["GOFLAGS"] = _build_goflags(env.get("GOFLAGS") or "", tags)
    env["GO"] = go_bin
    # --cmd 里常写裸 go，须与回执记录的 Go 一致。
    env["PATH"] = prepend_go_to_path(go_bin, env.get("PATH") or "")
    started = time.time()
    rc, out, err, timed_out = run_process_group(
        cmd,
        cwd=project_root,
        env=env,
        timeout=timeout_s,
        shell=True,
        merge_stderr=False,
    )
    if timed_out:
        rc = 124
    elapsed = round(time.time() - started, 3)
    combined = (out or "") + ("\n" + err if err else "")
    if log_path is not None:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text(combined, encoding="utf-8")
    record: Dict[str, Any] = {
        "tags": tags,
        "exit_code": rc,
        "timed_out": timed_out,
        "elapsed_s": elapsed,
        "log": str(log_path) if log_path else "",
        "output": combined,
    }
    if timed_out or rc != 0:
        error_kind = classify_go_infra_error(combined, timed_out=timed_out)
        if error_kind:
            record["error_kind"] = error_kind
    return record


def _evaluate_metrics(
    metrics: List[Tuple[str, "re.Pattern[str]"]],
    runs: Dict[str, Dict[str, Any]],
    metric_agg: str,
    higher_is_better: List[str],
    max_regression_pct: float,
    failures: List[str],
) -> List[Dict[str, Any]]:
    """逐项比对候选与基线输出中的质量指标，超退化阈值或缺失匹配时登记失败项。"""
    comparisons: List[Dict[str, Any]] = []
    for name, pattern in metrics:
        higher = name in higher_is_better
        entry: Dict[str, Any] = {"name": name, "agg": metric_agg, "higher_is_better": higher}
        values: Dict[str, Optional[float]] = {
            label: _aggregate(_extract(runs[label]["output"], pattern), metric_agg)
            for label in ("candidate", "baseline")
        }
        entry["candidate"] = values["candidate"]
        entry["baseline"] = values["baseline"]
        if values["candidate"] is None or values["baseline"] is None:
            missing = [lbl for lbl in ("candidate", "baseline") if values[lbl] is None]
            entry["delta_pct"] = None
            entry["ok"] = False
            failures.append(f"metric {name}: no match in {' and '.join(missing)} run output")
        else:
            base, cand = values["baseline"], values["candidate"]
            if base == 0:
                # 百分比容忍度在基线为 0 时无定义：退回绝对比较（零容差）。
                delta_pct: Optional[float] = None
                ok = cand >= base if higher else cand <= base
            else:
                delta_pct = (cand - base) / abs(base) * 100.0
                ok = delta_pct >= -max_regression_pct if higher else delta_pct <= max_regression_pct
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
                        f"(tolerated {max_regression_pct:g}%, {direction} is better)"
                    )
        comparisons.append(entry)
    return comparisons


def _print_summary(
    args: argparse.Namespace,
    runs: Dict[str, Dict[str, Any]],
    comparisons: List[Dict[str, Any]],
    identical: Optional[bool],
    out_path: Optional[Path],
    receipt: Dict[str, Any],
) -> None:
    """以可读文本格式向 stdout 打印双构建差分摘要与失败明细。"""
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
    for item in receipt["failures"]:
        print(f"  - {item}")


def _parse_args() -> argparse.Namespace:
    """解析双构建差分门禁的命令行参数。"""
    ap = argparse.ArgumentParser(
        description=(
            "Run one command under the candidate build tags and under the baseline "
            "(pure-Go fallback) tags, then gate on exit codes and quality metrics."
        )
    )
    ap.add_argument("--project-root", required=True, type=Path, help="Project tree the candidate command runs in")
    ap.add_argument("--baseline-tree", type=Path, help="Optional unmodified ARM64/pure-Go baseline tree (e.g. SOURCE_ROOT) for the baseline run")
    ap.add_argument("--work-dir", type=Path, help="Task work dir; logs and the default receipt go under it")
    ap.add_argument("--preflight", type=Path, help="Optional preflight.json for Go module proxy/cache environment")
    ap.add_argument("--go", help="Go binary (default: `go` from PATH)")
    ap.add_argument("--cmd", required=True, help="Shell command run in --project-root (and --baseline-tree if given), e.g. 'go test ./pkg -run X -count=1'")
    ap.add_argument("--candidate-tags", default="", help="Extra build tags for the candidate run (default: none)")
    ap.add_argument("--baseline-tags", default=None, help=f"Build tags for the pure-Go/ARM64 baseline run (default: empty with --baseline-tree, else {DEFAULT_BASELINE_TAGS})")
    ap.add_argument("--metric", action="append", default=[], metavar="NAME=REGEX", help="Quality metric extracted from the output; regex needs one capture group (repeatable)")
    ap.add_argument("--metric-agg", default="sum", choices=AGGREGATORS, help="How multiple matches of one metric are combined (default: sum)")
    ap.add_argument("--higher-is-better", action="append", default=[], metavar="NAME", help="Metric where a larger value is better (default: lower is better)")
    ap.add_argument("--max-regression-pct", type=float, default=DEFAULT_MAX_REGRESSION_PCT, help=f"Largest tolerated candidate regression per metric (default: {DEFAULT_MAX_REGRESSION_PCT})")
    ap.add_argument("--require-identical", action="store_true", help="Also require byte-identical normalized output between the two runs")
    ap.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT_S, help=f"Per-run timeout in seconds (default: {DEFAULT_TIMEOUT_S})")
    ap.add_argument("--output", type=Path, help="Receipt path (default: <work-dir>/reports/dual_build_diff.json)")
    ap.add_argument("--json", action="store_true", help="Print the receipt JSON to stdout instead of the summary")
    return ap.parse_args()


def main() -> int:
    """命令行入口：依次执行候选与基线构建，比对退出码与指标并写出差分回执。"""
    args = _parse_args()
    project_root = args.project_root.resolve()
    if not project_root.is_dir():
        print(f"go_dual_build_diff: ERROR: --project-root is not a directory: {project_root}", file=sys.stderr)
        return 1
    baseline_tree = args.baseline_tree.resolve() if args.baseline_tree is not None else None
    if baseline_tree is not None and not baseline_tree.is_dir():
        print(f"go_dual_build_diff: ERROR: --baseline-tree is not a directory: {baseline_tree}", file=sys.stderr)
        return 1
    baseline_tags = args.baseline_tags if args.baseline_tags is not None else ("" if baseline_tree is not None else DEFAULT_BASELINE_TAGS)
    args.baseline_tags = baseline_tags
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

    out_path = args.output or ((args.work_dir / "reports" / "dual_build_diff.json") if args.work_dir is not None else None)
    log_dir = (args.work_dir / "logs") if args.work_dir is not None else None

    runs: Dict[str, Dict[str, Any]] = {}
    for label, run_root, tags in (
        ("candidate", project_root, args.candidate_tags),
        ("baseline", baseline_tree or project_root, baseline_tags),
    ):
        log_path = (log_dir / f"dual_build_diff_{label}.log") if log_dir is not None else None
        runs[label] = _run_once(
            args.cmd, run_root, go_bin, tags, args.timeout, log_path,
            work_dir=args.work_dir, preflight=args.preflight,
        )

    failures: List[str] = []
    for label in ("candidate", "baseline"):
        run = runs[label]
        if run["timed_out"]:
            failures.append(f"{label} run timed out after {args.timeout}s")
        elif run["exit_code"] != 0:
            failures.append(f"{label} run failed with exit code {run['exit_code']} (tags={run['tags'] or 'none'})")
        error_kind = run.get("error_kind")
        if error_kind == "network_timeout":
            failures.append(
                f"{label} run error_kind=network_timeout: Go module download/network timeout; "
                "check `go_verify_gate.py go-env` proxy and GOMODCACHE settings before retrying"
            )
        elif error_kind == "dependency_auth":
            failures.append(
                f"{label} run error_kind=dependency_auth: private repository authentication failed; "
                "ask for a local checkout path and use a replace directive"
            )

    comparisons = _evaluate_metrics(
        metrics, runs, args.metric_agg, args.higher_is_better, args.max_regression_pct, failures
    )
    identical: Optional[bool] = None
    if args.require_identical:
        identical = _normalize(runs["candidate"]["output"]) == _normalize(runs["baseline"]["output"])
        if not identical:
            failures.append("normalized output differs between candidate and baseline (--require-identical)")

    run_kinds = [runs[label].get("error_kind") for label in ("candidate", "baseline")]
    top_error_kind = (
        "dependency_auth" if "dependency_auth" in run_kinds
        else ("network_timeout" if "network_timeout" in run_kinds else None)
    )
    receipt = {
        "schema_version": SCHEMA_VERSION,
        "generated_at": _now_iso(),
        "project_root": str(project_root),
        **({"baseline_tree": str(baseline_tree)} if baseline_tree is not None else {}),
        "go": go_version,
        "cmd": args.cmd,
        "candidate_tags": args.candidate_tags,
        "baseline_tags": args.baseline_tags,
        "max_regression_pct": args.max_regression_pct,
        "require_identical": bool(args.require_identical),
        "runs": {
            label: {
                **{k: run[k] for k in ("tags", "exit_code", "timed_out", "elapsed_s", "log")},
                **({"error_kind": run["error_kind"]} if run.get("error_kind") else {}),
            }
            for label, run in runs.items()
        },
        "comparisons": comparisons,
        "identical_output": identical,
        "passed": not failures,
        "failures": failures,
    }
    if top_error_kind:
        receipt["error_kind"] = top_error_kind

    if out_path is not None:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(receipt, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    if args.json:
        print(json.dumps(receipt, ensure_ascii=False, indent=2))
    else:
        _print_summary(args, runs, comparisons, identical, out_path, receipt)
    return 0 if receipt["passed"] else 2


if __name__ == "__main__":
    sys.exit(main())
