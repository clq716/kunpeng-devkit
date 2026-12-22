#!/usr/bin/env python3
"""Stage review bundles, promote (--apply / --auto-promote), and atomically rollback assets.

Syncs promoted batches to go-kunpeng-migration/assets/plan9-arm64/, updates BACKLOG.md,
re-runs `asset_registry.py validate --strict` (auto-rolling back on any error), and
updates doc/source-migration/go-kunpeng-migration/ provenance ledger & Markdown report.
Python 3.9+ stdlib only.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import shutil
import sys
from typing import Any, Dict, List, Optional, Tuple
import uuid

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))

import asset_verify_gate  # noqa: E402
import provenance_report  # noqa: E402
import target_bridge  # noqa: E402


def _payload_operators(bundle: Dict[str, Any]) -> List[Path]:
    operators_dir = bundle["dir"] / "payload" / "operators"
    return sorted(operators_dir.glob("*.json")) if operators_dir.is_dir() else []


def _tier_evidence(bundle: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """晋升时核对三项证据：可机检适用性、路由正反样例与远端实测，返回每个算子的证据与缺项。

    证据取自该包的验证报告与 `manifest.json` 的 `routing_test_cases`。分层角色不在这里定，仍由目标 Skill 的
    同一条规则推出：实现了且带可机检适用性才是 fast-path。所以适用性草案齐备但另两项缺任一项时，草案从
    `applicability` 移到不参与匹配的 `applicability_pending`，算子按 reference-only 入库；
    `promotion_report.py` 在补齐证据后给出晋升建议。
    """
    verify = bundle.get("verify_report") or {}
    samples = ((verify.get("gates") or {}).get("gate4_routing_collision") or {}).get("routing_samples") or {}
    measured = bool(verify.get("arm64_runtime_verified"))
    decisions: Dict[str, Dict[str, Any]] = {}
    for path in _payload_operators(bundle):
        doc = json.loads(path.read_text(encoding="utf-8"))
        draft = doc.get("applicability") or doc.get("applicability_pending")
        positive = int((samples.get(path.stem) or {}).get("positive", 0))
        negative = int((samples.get(path.stem) or {}).get("negative", 0))
        missing = [
            name for name, met in (
                ("applicability", bool(draft)), ("routing_samples", positive > 0 and negative > 0), ("measured_920b", measured),
            ) if not met
        ]
        if draft:
            doc.pop("applicability", None)
            doc.pop("applicability_pending", None)
            doc["applicability" if not missing else "applicability_pending"] = draft
            path.write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        decisions[path.stem] = {
            "applicability": bool(draft), "routing_positive": positive, "routing_negative": negative,
            "measured_920b": measured, "missing": missing,
        }
    return decisions


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _discover_staging_bundles(work_dir: Path) -> List[Path]:
    st_root = work_dir / "staging"
    if not st_root.is_dir():
        return []
    bundles: List[Path] = []
    for p in sorted(st_root.iterdir()):
        if not p.is_dir() or p.name == "rejected" or p.name.startswith("_"):
            continue
        if (p / "payload").is_dir():
            bundles.append(p)
    return bundles


def _read_bundle_info(bundle_dir: Path) -> Dict[str, Any]:
    mf = bundle_dir / "manifest.json"
    vr = bundle_dir / "verify_report.json"
    manifest = json.loads(mf.read_text(encoding="utf-8")) if mf.is_file() else {}
    verify = json.loads(vr.read_text(encoding="utf-8")) if vr.is_file() else None
    payload_files = [
        p.relative_to(bundle_dir / "payload").as_posix()
        for p in sorted((bundle_dir / "payload").rglob("*"))
        if p.is_file()
    ]
    return {
        "dir": bundle_dir,
        "asset_id": manifest.get("asset_id") or bundle_dir.name,
        "asset_kind": manifest.get("asset_kind") or _infer_asset_kind(payload_files),
        "domain": manifest.get("domain", ""),
        "variant_triage": manifest.get("variant_triage", "single_source"),
        "source_projects": manifest.get("source_projects") or [],
        "summary": manifest.get("summary", ""),
        "manifest": manifest,
        "verify_report": verify,
        "payload_files": payload_files,
    }


def _infer_asset_kind(payload_files: List[str]) -> str:
    if any(f.startswith("optimizations/kernels/") for f in payload_files):
        return "kernel"
    if any(f.startswith("optimizations/skeletons/") for f in payload_files):
        return "skeleton"
    if any(f.startswith("atoms/primitives/") for f in payload_files):
        return "primitive"
    if any(f.startswith("optimizations/playbooks/") for f in payload_files):
        return "playbook"
    if any(f == "atoms/isa-mapping.csv" for f in payload_files):
        return "isa-mapping"
    return "operator"


def _prune_backlog_md(assets_dir: Path, promoted_op_ids: List[str]) -> int:
    backlog_md = assets_dir / "optimizations" / "BACKLOG.md"
    if not backlog_md.is_file() or not promoted_op_ids:
        return 0
    op_set = set(promoted_op_ids)
    orig_lines = backlog_md.read_text(encoding="utf-8").splitlines()
    kept: List[str] = []
    removed = 0
    for line in orig_lines:
        m = re.match(r"^\|\s*`([^`]+)`\s*\|", line)
        if m and m.group(1) in op_set:
            removed += 1
            continue
        kept.append(line)
    if removed > 0:
        backlog_md.write_text("\n".join(kept) + "\n", encoding="utf-8")
    return removed


def write_stage_summary(work_dir: Path, target_skill: Path) -> Dict[str, Any]:
    reports_dir = work_dir / "reports"
    reports_dir.mkdir(parents=True, exist_ok=True)
    bundles = [_read_bundle_info(b) for b in _discover_staging_bundles(work_dir)]

    ready = []
    pending_verify = []
    failed = []
    for b in bundles:
        vr = b["verify_report"]
        if vr is None:
            pending_verify.append(b)
        elif vr.get("ok"):
            ready.append(b)
        else:
            failed.append(b)

    md_lines = [
        "# 暂存资产审阅摘要",
        "",
        f"- 生成时间：{_utc_now()}",
        f"- 目标迁移 Skill：`{target_skill}`",
        f"- 通过门禁待合入：{len(ready)}，未运行门禁：{len(pending_verify)}，门禁未通过：{len(failed)}",
        "",
        "| 候选 ID | 类型 | 差异分流 | 离线四门禁 | 920B 真机 | 来源项目 | 载荷文件数 |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    for b in bundles:
        vr = b["verify_report"] or {}
        local_ok = "通过" if vr.get("local_gates_ok") else ("未检" if not vr else "失败")
        if vr and vr.get("has_kernels") is False:
            hw_ok = "不适用"
        else:
            hw_ok = "通过" if vr.get("arm64_runtime_verified") else "未验"
        projs = ", ".join(
            str(p.get("name") or p.get("project_id") or p) if isinstance(p, dict) else str(p)
            for p in b["source_projects"]
        ) or "—"
        md_lines.append(
            f"| `{b['asset_id']}` | `{b['asset_kind']}` | `{b['variant_triage']}` | {local_ok} | {hw_ok} | {projs} | {len(b['payload_files'])} |"
        )
    md_lines.append("")

    (reports_dir / "REVIEW_SUMMARY.md").write_text("\n".join(md_lines), encoding="utf-8")

    metrics: Dict[str, Any] = {
        "schema_version": 1,
        "generated_at": _utc_now(),
        "staging_total": len(bundles),
        "ready_to_promote": len(ready),
        "pending_verify": len(pending_verify),
        "failed_verify": len(failed),
    }
    corpus_file = work_dir / "corpus" / "global_corpus_index.json"
    if corpus_file.is_file():
        cidx = json.loads(corpus_file.read_text(encoding="utf-8"))
        metrics["corpus_repos_analyzed"] = cidx.get("repos_analyzed", 0)
        metrics["corpus_coverage_percent"] = cidx.get("coverage_percent", 0.0)
        metrics["corpus_bucket_counts"] = cidx.get("bucket_counts", {})
    (reports_dir / "harvest_metrics.json").write_text(
        json.dumps(metrics, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    return {
        "ok": True,
        "review_summary": str(reports_dir / "REVIEW_SUMMARY.md"),
        "metrics_file": str(reports_dir / "harvest_metrics.json"),
        **metrics,
    }


def _backup_target_before_write(
    rollback_dir: Path,
    assets_dir: Path,
    doc_dir: Path,
    rel_paths: List[str],
) -> Dict[str, Any]:
    rollback_dir.mkdir(parents=True, exist_ok=True)
    files_backup = rollback_dir / "assets_backup"
    files_backup.mkdir(parents=True, exist_ok=True)

    overwritten: List[str] = []
    created: List[str] = []
    # Always back up BACKLOG.md too because promotion may prune rows from it
    all_rels = sorted(set(rel_paths) | {"optimizations/BACKLOG.md"})
    for rel in all_rels:
        dst = assets_dir / rel
        if dst.is_file():
            bak = files_backup / rel
            bak.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(dst, bak)
            overwritten.append(rel)
        elif rel != "optimizations/BACKLOG.md":
            created.append(rel)

    doc_backup = rollback_dir / "doc_backup"
    doc_backup.mkdir(parents=True, exist_ok=True)
    doc_had_files: List[str] = []
    for fname in (provenance_report.LEDGER_FILENAME, provenance_report.REPORT_FILENAME):
        dp = doc_dir / fname
        if dp.is_file():
            shutil.copy2(dp, doc_backup / fname)
            doc_had_files.append(fname)

    bmeta = {
        "schema_version": 1,
        "created_at": _utc_now(),
        "assets_dir": str(assets_dir),
        "doc_dir": str(doc_dir),
        "overwritten": overwritten,
        "created": created,
        "doc_had_files": doc_had_files,
    }
    (rollback_dir / "backup_manifest.json").write_text(
        json.dumps(bmeta, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    return bmeta


def rollback_batch(
    work_dir: Path,
    target_skill: Path,
    batch_id: str,
    doc_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    rollback_dir = work_dir.resolve() / "rollback" / batch_id
    bm_path = rollback_dir / "backup_manifest.json"
    if not bm_path.is_file():
        raise FileNotFoundError(f"Rollback snapshot not found for batch '{batch_id}': {bm_path}")
    bmeta = json.loads(bm_path.read_text(encoding="utf-8"))
    assets_dir = target_bridge.target_assets_dir(target_skill)
    resolved_doc = provenance_report.resolve_doc_dir(target_skill, doc_dir)

    for rel in bmeta.get("created") or []:
        p = assets_dir / rel
        if p.is_file():
            p.unlink()
            # Clean empty parent kernel/skeleton directories cleanly
            try:
                if p.parent != assets_dir and not any(p.parent.iterdir()):
                    p.parent.rmdir()
            except OSError:
                pass

    files_backup = rollback_dir / "assets_backup"
    for rel in bmeta.get("overwritten") or []:
        bak = files_backup / rel
        if bak.is_file():
            dst = assets_dir / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(bak, dst)

    doc_backup = rollback_dir / "doc_backup"
    had_docs = set(bmeta.get("doc_had_files") or [])
    for fname in (provenance_report.LEDGER_FILENAME, provenance_report.REPORT_FILENAME):
        dst = resolved_doc / fname
        if fname in had_docs and (doc_backup / fname).is_file():
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(doc_backup / fname, dst)
        elif fname not in had_docs and dst.is_file():
            dst.unlink()

    val = target_bridge.run_asset_validate(target_skill, strict=True)
    return {
        "ok": bool(val.get("ok")),
        "rolled_back_batch": batch_id,
        "deleted_files": len(bmeta.get("created") or []),
        "restored_files": len(bmeta.get("overwritten") or []),
        "post_rollback_validate": val,
    }


def promote_bundles(
    work_dir: Path,
    target_skill: Path,
    auto_promote: bool = False,
    allow_unverified_arm64: bool = False,
    doc_dir: Optional[Path] = None,
    batch_id: Optional[str] = None,
) -> Dict[str, Any]:
    work_dir = work_dir.resolve()
    assets_dir = target_bridge.target_assets_dir(target_skill)
    resolved_doc = provenance_report.resolve_doc_dir(target_skill, doc_dir)
    bid = batch_id or f"batch-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"

    bundles = [_read_bundle_info(b) for b in _discover_staging_bundles(work_dir)]
    eligible: List[Dict[str, Any]] = []
    rejected: List[Dict[str, Any]] = []
    deferred: List[Dict[str, Any]] = []

    for b in bundles:
        vr = b["verify_report"]
        if vr is None:
            deferred.append({"asset_id": b["asset_id"], "reason": "verify_report.json missing"})
            continue
        if not vr.get("ok") or not vr.get("local_gates_ok"):
            rejected.append({"asset_id": b["asset_id"], "reason": "quality gates failed"})
            if auto_promote:
                rej_dst = work_dir / "staging" / "rejected" / b["dir"].name
                rej_dst.parent.mkdir(parents=True, exist_ok=True)
                if rej_dst.exists():
                    shutil.rmtree(rej_dst)
                shutil.move(str(b["dir"]), str(rej_dst))
            continue
        needs_arm64_runtime = bool(vr.get("has_kernels", b["asset_kind"] == "kernel"))
        if auto_promote and needs_arm64_runtime and not vr.get("arm64_runtime_verified") and not allow_unverified_arm64:
            deferred.append(
                {
                    "asset_id": b["asset_id"],
                    "reason": "arm64_runtime_verified is false (configure --arm64-host or pass --allow-unverified-arm64)",
                }
            )
            continue
        eligible.append(b)

    if not eligible:
        stage_info = write_stage_summary(work_dir, target_skill)
        return {
            "ok": True,
            "promoted_count": 0,
            "batch_id": bid,
            "rejected": rejected,
            "deferred": deferred,
            "stage_summary": stage_info,
        }

    all_rel_paths = [f for b in eligible for f in b["payload_files"]]
    rollback_dir = work_dir / "rollback" / bid
    _backup_target_before_write(rollback_dir, assets_dir, resolved_doc, all_rel_paths)

    promoted_records: List[Dict[str, Any]] = []
    promoted_op_ids: List[str] = []
    asset_reg_mod = target_bridge.import_asset_registry(target_skill)
    for b in eligible:
        # Determine added vs upgraded
        existed = any((assets_dir / rel).is_file() for rel in b["payload_files"] if not rel.endswith(("isa-mapping.csv", "index.json")))
        decisions = _tier_evidence(b)
        # 负载里的算子与对应 meta.json 按目标 Skill 的规则盖上角色，两处一致才过得了晋升后的严格校验。
        roles = asset_verify_gate.stamp_tier_roles(asset_reg_mod, _payload_operators(b))
        for oid, decision in decisions.items():
            decision["tier_role"] = roles[oid]
        asset_verify_gate.overlay_payload_onto_assets(b["dir"] / "payload", assets_dir)
        for rel in b["payload_files"]:
            if rel.startswith("operators/") and rel.endswith(".json"):
                promoted_op_ids.append(Path(rel).stem)

        g5 = (b["verify_report"].get("gates") or {}).get("gate5_remote_920b") or {}
        hw_details = g5.get("details") or {}
        hw_summary = None
        if g5.get("executed") and hw_details.get("kernels"):
            k0 = hw_details["kernels"][0]
            hw_summary = {
                "verified": bool(k0.get("ok")),
                "verified_at": hw_details.get("verified_at") or _utc_now(),
                "arch": hw_details.get("arch", "arm64"),
                "has_sve": "sve" in (hw_details.get("cpu_features") or []),
                "tiers": k0.get("tiers") or [],
            }

        promoted_records.append(
            {
                "asset_id": b["asset_id"],
                "asset_kind": b["asset_kind"],
                "domain": b["domain"],
                "action": "upgraded" if existed else "added",
                "variant_triage": b["variant_triage"],
                "source_projects": b["source_projects"],
                "summary": b["summary"],
                "arm64_920b": hw_summary,
                # 分层角色与三项证据随晋升记录写入来源账本。
                "tier_role": (decisions[b["asset_id"]]["tier_role"] if b["asset_id"] in decisions
                              else asset_verify_gate.REFERENCE_ONLY),
                "tier_evidence": decisions,
            }
        )

    pruned_backlog = _prune_backlog_md(assets_dir, promoted_op_ids)
    val = target_bridge.run_asset_validate(target_skill, strict=True)
    if not val.get("ok"):
        rb = rollback_batch(work_dir, target_skill, bid, doc_dir=resolved_doc)
        return {
            "ok": False,
            "error": "Post-promotion strict validation failed; batch was automatically rolled back",
            "validation": val,
            "rollback": rb,
        }

    prov = provenance_report.record_promotion(target_skill, resolved_doc, bid, promoted_records)
    # Move promoted bundles into promoted archive inside work_dir so re-runs stay idempotent
    promoted_archive = work_dir / "staging" / "_promoted" / bid
    promoted_archive.mkdir(parents=True, exist_ok=True)
    for b in eligible:
        shutil.move(str(b["dir"]), str(promoted_archive / b["dir"].name))

    stage_info = write_stage_summary(work_dir, target_skill)
    return {
        "ok": True,
        "batch_id": bid,
        "promoted_count": len(promoted_records),
        "promoted_assets": [r["asset_id"] for r in promoted_records],
        "pruned_backlog_rows": pruned_backlog,
        "rejected": rejected,
        "deferred": deferred,
        "rollback_snapshot": str(rollback_dir),
        "provenance": prov,
        "post_validate": val,
        "stage_summary": stage_info,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Stage, promote (--apply / --auto-promote), or rollback harvested assets.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_st = sub.add_parser("stage", help="Summarize staging bundles into REVIEW_SUMMARY.md without modifying target skill")
    p_st.add_argument("--work-dir", type=Path, required=True)
    p_st.add_argument("--target-skill", type=Path)

    p_pr = sub.add_parser("promote", help="Promote verified staging bundles into go-kunpeng-migration/assets/plan9-arm64")
    p_pr.add_argument("--work-dir", type=Path, required=True)
    p_pr.add_argument("--target-skill", type=Path)
    p_pr.add_argument("--doc-dir", type=Path, help="Override provenance report doc directory")
    mode_grp = p_pr.add_mutually_exclusive_group(required=True)
    mode_grp.add_argument("--apply", action="store_true", help="Explicitly apply verified staging bundles")
    mode_grp.add_argument("--auto-promote", action="store_true", help="Unattended batch auto-promote mode")
    p_pr.add_argument("--allow-unverified-arm64", action="store_true", help="Allow auto-promote without Gate 5 920B run")
    p_pr.add_argument("--batch-id", help="Optional explicit batch identifier")

    p_rb = sub.add_parser("rollback", help="Atomically rollback a promoted batch and sync provenance report")
    p_rb.add_argument("--work-dir", type=Path, required=True)
    p_rb.add_argument("--target-skill", type=Path)
    p_rb.add_argument("--doc-dir", type=Path)
    p_rb.add_argument("--batch-id", required=True)

    args = parser.parse_args()
    try:
        target = target_bridge.resolve_target_skill(args.target_skill)
        if args.cmd == "stage":
            res = write_stage_summary(args.work_dir.resolve(), target)
            print(json.dumps(res, indent=2, ensure_ascii=False))
            return 0
        if args.cmd == "promote":
            res = promote_bundles(
                work_dir=args.work_dir.resolve(),
                target_skill=target,
                auto_promote=bool(args.auto_promote),
                allow_unverified_arm64=bool(args.allow_unverified_arm64),
                doc_dir=args.doc_dir,
                batch_id=args.batch_id,
            )
            print(json.dumps(res, indent=2, ensure_ascii=False))
            return 0 if res.get("ok") else 1
        if args.cmd == "rollback":
            res = rollback_batch(
                work_dir=args.work_dir.resolve(),
                target_skill=target,
                batch_id=args.batch_id,
                doc_dir=args.doc_dir,
            )
            print(json.dumps(res, indent=2, ensure_ascii=False))
            return 0 if res.get("ok") else 1
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
