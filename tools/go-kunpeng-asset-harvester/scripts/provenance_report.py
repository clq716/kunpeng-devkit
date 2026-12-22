#!/usr/bin/env python3
"""Maintain the decoupled asset provenance ledger and Markdown report for go-kunpeng-migration.

Stored under doc/source-migration/go-kunpeng-migration/ (outside assets/plan9-arm64/)
so concrete open-source project names are tracked transparently without polluting
the runtime 3-library assets or triggering strict sanitization bans.
Python 3.9+ stdlib only.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys
from typing import Any, Dict, List, Optional

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))

import target_bridge  # noqa: E402

LEDGER_FILENAME = "asset-provenance-ledger.json"
REPORT_FILENAME = "资产沉淀报告.md"
BASELINE_PROJECT_ID = "baseline-pre-harvester"


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".tmp.{os.getpid()}")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def resolve_doc_dir(target_skill: Path, explicit_doc_dir: Optional[Path] = None) -> Path:
    if explicit_doc_dir:
        return explicit_doc_dir.resolve()
    return target_bridge.default_provenance_dir(target_skill).resolve()


def ledger_path(doc_dir: Path) -> Path:
    return doc_dir / LEDGER_FILENAME


def report_path(doc_dir: Path) -> Path:
    return doc_dir / REPORT_FILENAME


def _snapshot_registry_counts(target_skill: Path) -> TupleDict:
    reg_mod = target_bridge.import_asset_registry(target_skill)
    reg = reg_mod.load_registry(target_bridge.target_assets_dir(target_skill))
    ops = reg["operators"]
    backlog = [k for k, v in ops.items() if v.get("optimization_status") == "backlog"]
    return {
        "isa_mapping_rows": reg["atoms"]["isa_mapping_rows"],
        "primitives": sorted(reg["atoms"]["primitives"].keys()),
        "abi_patterns": sorted(reg["atoms"]["abi_patterns"].keys()),
        "operators": sorted(ops.keys()),
        "kernels": sorted(reg["optimizations"]["kernels"].keys()),
        "skeletons": sorted(reg["optimizations"]["skeletons"].keys()),
        "playbooks": sorted(reg["optimizations"]["playbooks"].keys()),
        "backlog": sorted(backlog),
        "raw_registry": reg,
    }


TupleDict = Dict[str, Any]


def load_or_init_ledger(target_skill: Path, doc_dir: Path) -> Dict[str, Any]:
    lp = ledger_path(doc_dir)
    if lp.is_file():
        doc = json.loads(lp.read_text(encoding="utf-8"))
    else:
        doc = {
            "schema_version": 1,
            "target_skill": "go-kunpeng-migration",
            "created_at": _utc_now(),
            "updated_at": _utc_now(),
            "last_920b_audit": None,
            "projects": {},
            "assets": {},
            "batches": [],
        }

    snap = _snapshot_registry_counts(target_skill)
    reg = snap["raw_registry"]

    if BASELINE_PROJECT_ID not in doc["projects"]:
        doc["projects"][BASELINE_PROJECT_ID] = {
            "project_id": BASELINE_PROJECT_ID,
            "display_name": "既有存量基线资产（自动化沉淀前）",
            "go_module": "",
            "git_rev": "",
            "mode": "baseline",
            "first_seen_at": _utc_now(),
            "last_updated_at": _utc_now(),
            "contributions": [],
        }

    def _ensure_asset(key: str, kind: str, aid: str, domain: str = "") -> None:
        if key not in doc["assets"]:
            doc["assets"][key] = {
                "asset_key": key,
                "kind": kind,
                "id": aid,
                "domain": domain,
                "origin_projects": [BASELINE_PROJECT_ID],
                "verified_by_projects": [],
                "variant_triage": "baseline",
                "batches": [],
                "arm64_920b": None,
            }

    for pid in snap["primitives"]:
        pdoc = reg["atoms"]["primitives"][pid]
        _ensure_asset(f"primitive:{pid}", "primitive", pid, pdoc.get("domain", ""))
    for aid in snap["abi_patterns"]:
        _ensure_asset(f"abi-pattern:{aid}", "abi-pattern", aid, "abi")
    for kid in snap["kernels"]:
        odoc = reg["operators"].get(kid, {})
        _ensure_asset(f"kernel:{kid}", "kernel", kid, odoc.get("domain", ""))
    for sid in snap["skeletons"]:
        odoc = reg["operators"].get(sid, {})
        _ensure_asset(f"skeleton:{sid}", "skeleton", sid, odoc.get("domain", ""))
    for pbid in snap["playbooks"]:
        _ensure_asset(f"playbook:{pbid}", "playbook", pbid, "optimization-pattern")

    doc["updated_at"] = _utc_now()
    return doc


def record_promotion(
    target_skill: Path,
    doc_dir: Path,
    batch_id: str,
    promoted_items: List[Dict[str, Any]],
) -> Dict[str, Any]:
    doc = load_or_init_ledger(target_skill, doc_dir)
    now = _utc_now()

    batch_record = {
        "batch_id": batch_id,
        "promoted_at": now,
        "item_count": len(promoted_items),
        "items": [],
    }

    for item in promoted_items:
        asset_id = item["asset_id"]
        asset_kind = item.get("asset_kind", "kernel")
        asset_key = f"{asset_kind}:{asset_id}"
        action = item.get("action", "added")
        triage = item.get("variant_triage", "single_source")
        domain = item.get("domain", "")
        hw_summary = item.get("arm64_920b")
        src_projects = item.get("source_projects") or []
        if not src_projects:
            src_projects = [{"project_id": "manual-staging", "display_name": "手工暂存资产", "mode": "manual"}]

        proj_ids: List[str] = []
        for sp in src_projects:
            pid = sp.get("project_id") or sp.get("slug") or sp.get("name") or "unknown"
            proj_ids.append(pid)
            pentry = doc["projects"].setdefault(
                pid,
                {
                    "project_id": pid,
                    "display_name": sp.get("display_name") or sp.get("name") or pid,
                    "go_module": sp.get("go_module", ""),
                    "git_rev": sp.get("git_rev", ""),
                    "mode": sp.get("mode", "dual-arch-diff"),
                    "first_seen_at": now,
                    "last_updated_at": now,
                    "contributions": [],
                },
            )
            pentry["last_updated_at"] = now
            if sp.get("go_module"):
                pentry["go_module"] = sp["go_module"]
            if sp.get("git_rev"):
                pentry["git_rev"] = sp["git_rev"]
            pentry["contributions"].append(
                {
                    "batch_id": batch_id,
                    "asset_key": asset_key,
                    "asset_id": asset_id,
                    "asset_kind": asset_kind,
                    "action": action,
                    "variant_triage": triage,
                    "recorded_at": now,
                    "summary": item.get("summary", ""),
                }
            )

        aentry = doc["assets"].get(asset_key)
        if aentry is None:
            aentry = {
                "asset_key": asset_key,
                "kind": asset_kind,
                "id": asset_id,
                "domain": domain,
                "origin_projects": list(dict.fromkeys(proj_ids)),
                "verified_by_projects": [],
                "variant_triage": triage,
                "batches": [batch_id],
                "arm64_920b": hw_summary,
            }
            doc["assets"][asset_key] = aentry
        else:
            if (
                action == "added"
                and aentry.get("origin_projects") == [BASELINE_PROJECT_ID]
                and not aentry.get("batches")
            ):
                aentry["origin_projects"] = list(dict.fromkeys(proj_ids))
            else:
                for pid in proj_ids:
                    if pid not in aentry["origin_projects"] and pid not in aentry["verified_by_projects"]:
                        aentry["verified_by_projects"].append(pid)
            if batch_id not in aentry["batches"]:
                aentry["batches"].append(batch_id)
            if triage:
                aentry["variant_triage"] = triage
            if hw_summary:
                aentry["arm64_920b"] = hw_summary
        # 分层角色与得出它的三项证据（适用性、路由样例、远端实测）随资产入库，晋升报告据此复核。
        if item.get("tier_role"):
            aentry["tier_role"] = item["tier_role"]
            aentry["tier_evidence"] = dict(item.get("tier_evidence") or {})

        batch_record["items"].append(
            {
                "asset_key": asset_key,
                "action": action,
                "projects": proj_ids,
                "variant_triage": triage,
            }
        )

    doc["batches"].append(batch_record)
    doc["updated_at"] = now
    _save_and_render(target_skill, doc_dir, doc)
    return {"ok": True, "batch_id": batch_id, "ledger": str(ledger_path(doc_dir)), "report": str(report_path(doc_dir))}


def record_hardware_audit(
    target_skill: Path,
    doc_dir: Path,
    hw_report: Dict[str, Any],
) -> Dict[str, Any]:
    doc = load_or_init_ledger(target_skill, doc_dir)
    now = _utc_now()
    features = sorted(hw_report.get("cpu_features") or [])
    verified_at = hw_report.get("verified_at") or now

    updated = 0
    for k in hw_report.get("kernels") or []:
        kid = k["kernel_id"]
        akey = f"kernel:{kid}"
        tiers_summary = []
        for t in k.get("tiers") or []:
            tiers_summary.append(
                {
                    "tier": t["tier"],
                    "diff_ok": bool(t.get("diff_ok")),
                    "guard_ok": bool(t.get("guard_ok")),
                    "skipped": bool(t.get("skipped")),
                    "error": t.get("error") or "",
                    "speedup_vs_scalar": t.get("speedup_vs_scalar") or {},
                }
            )
        entry = doc["assets"].setdefault(
            akey,
            {
                "asset_key": akey,
                "kind": "kernel",
                "id": kid,
                "domain": "",
                "origin_projects": [BASELINE_PROJECT_ID],
                "verified_by_projects": [],
                "variant_triage": "baseline",
                "batches": [],
                "arm64_920b": None,
            },
        )
        entry["arm64_920b"] = {
            "verified": bool(k.get("ok")),
            "verified_at": verified_at,
            "arch": hw_report.get("arch", "arm64"),
            "has_sve": "sve" in features,
            "tiers": tiers_summary,
        }
        updated += 1

    doc["last_920b_audit"] = {
        "verified_at": verified_at,
        "arch": hw_report.get("arch", "arm64"),
        "has_sve": "sve" in features,
        "has_dotprod": "asimddp" in features,
        "has_crc32": "crc32" in features,
        "has_pmull": "pmull" in features,
        "kernel_count": hw_report.get("kernel_count", updated),
        "passed": hw_report.get("passed", 0),
        "failed": hw_report.get("failed", 0),
    }
    doc["updated_at"] = now
    _save_and_render(target_skill, doc_dir, doc)
    return {
        "ok": True,
        "updated_kernels": updated,
        "passed": doc["last_920b_audit"]["passed"],
        "failed": doc["last_920b_audit"]["failed"],
        "ledger": str(ledger_path(doc_dir)),
        "report": str(report_path(doc_dir)),
    }


def rollback_batch(target_skill: Path, doc_dir: Path, batch_id: str) -> Dict[str, Any]:
    doc = load_or_init_ledger(target_skill, doc_dir)
    doc["batches"] = [b for b in doc.get("batches", []) if b.get("batch_id") != batch_id]

    for pid in list(doc["projects"].keys()):
        if pid == BASELINE_PROJECT_ID:
            continue
        p = doc["projects"][pid]
        p["contributions"] = [c for c in p.get("contributions", []) if c.get("batch_id") != batch_id]
        if not p["contributions"]:
            del doc["projects"][pid]

    snap = _snapshot_registry_counts(target_skill)
    live_keys = (
        {f"primitive:{x}" for x in snap["primitives"]}
        | {f"abi-pattern:{x}" for x in snap["abi_patterns"]}
        | {f"kernel:{x}" for x in snap["kernels"]}
        | {f"skeleton:{x}" for x in snap["skeletons"]}
        | {f"playbook:{x}" for x in snap["playbooks"]}
    )
    active_pids = set(doc["projects"].keys())
    for akey in list(doc["assets"].keys()):
        a = doc["assets"][akey]
        a["batches"] = [b for b in a.get("batches", []) if b != batch_id]
        a["origin_projects"] = [p for p in a.get("origin_projects", []) if p in active_pids] or [BASELINE_PROJECT_ID]
        a["verified_by_projects"] = [p for p in a.get("verified_by_projects", []) if p in active_pids]
        if akey not in live_keys:
            del doc["assets"][akey]

    doc["updated_at"] = _utc_now()
    _save_and_render(target_skill, doc_dir, doc)
    return {"ok": True, "rolled_back_batch": batch_id}


def render_markdown(target_skill: Path, doc: Dict[str, Any]) -> str:
    snap = _snapshot_registry_counts(target_skill)
    real_projects = [
        p for pid, p in sorted(doc.get("projects", {}).items()) if pid != BASELINE_PROJECT_ID
    ]
    kernels_meta = [
        a for a in doc.get("assets", {}).values() if a.get("kind") == "kernel"
    ]
    hw_passed = sum(1 for a in kernels_meta if (a.get("arm64_920b") or {}).get("verified") is True)
    hw_total = len(snap["kernels"])
    audit = doc.get("last_920b_audit")

    lines: List[str] = [
        "# go-kunpeng-migration 资产沉淀与溯源报告",
        "",
        f"> 最后更新时间：{doc.get('updated_at', '')}（由 `provenance_report.py` 从 `asset-provenance-ledger.json` 自动渲染，不进入迁移 Skill 运行时上下文）",
        "",
        "## 1. 三库资产总览",
        "",
        "| 指标 | 当前数量 | 说明 |",
        "| --- | --- | --- |",
        f"| 指令映射（`atoms/isa-mapping.csv`） | {snap['isa_mapping_rows']} | amd64 到 ARM64 Plan 9 映射行 |",
        f"| 内联原语集（`atoms/primitives/`） | {len(snap['primitives'])} | freestanding C99/ACLE 原语头文件 |",
        f"| ABI 结构模板（`atoms/abi-patterns/`） | {len(snap['abi_patterns'])} | 函数框架与缓存同步模板 |",
        f"| 算子契约总数（`operators/`） | {len(snap['operators'])} | 含已实现与待补齐契约 |",
        f"| 独立 Kernel（`optimizations/kernels/`） | {len(snap['kernels'])} | 可直接编译复用的多档 C kernel |",
        f"| 循环骨架（`optimizations/skeletons/`） | {len(snap['skeletons'])} | 复杂状态机与多流解码骨架 |",
        f"| 优化范式（`optimizations/playbooks/`） | {len(snap['playbooks'])} | 跨架构向量重构指南 |",
        f"| 待补齐算子（`BACKLOG.md`） | {len(snap['backlog'])} | 尚待补齐 C kernel 的纯契约算子 |",
        f"| 已记录溯源项目数 | {len(real_projects)} | 不含初始化前存量基线组 |",
        f"| 鲲鹏 920B 真机验收通过 | {hw_passed} / {hw_total} | 独立 Kernel 真机多档差分与保护页通过数 |",
        "",
    ]

    if audit:
        lines.extend(
            [
                "## 2. 最近一次远程鲲鹏 920B（SVE）验收态势",
                "",
                f"- 验收时间：{audit.get('verified_at', '')}",
                f"- 远端架构：`{audit.get('arch', 'arm64')}`（SVE={audit.get('has_sve')}, DotProd={audit.get('has_dotprod')}, CRC32={audit.get('has_crc32')}, PMULL={audit.get('has_pmull')}）",
                f"- 验收结果：{audit.get('passed', 0)} 通过 / {audit.get('failed', 0)} 失败（共 {audit.get('kernel_count', 0)} 个 Kernel）",
                "",
            ]
        )

    lines.extend(
        [
            "## 3. 按项目溯源（基于哪些项目沉淀了哪些资产）",
            "",
        ]
    )
    if not real_projects:
        lines.append("当前尚未通过自动化沉淀流程合入外部开源项目增量；现有资产均归属于下方基线组。")
        lines.append("")
    else:
        lines.extend(
            [
                "| 项目 | Go Module / 版本 | 采集模式 | 沉淀资产明细 | 差异分流 | 最近更新 |",
                "| --- | --- | --- | --- | --- | --- |",
            ]
        )
        for p in real_projects:
            mod_rev = " / ".join(x for x in (p.get("go_module"), p.get("git_rev")) if x) or "—"
            contribs = p.get("contributions") or []
            detail = ", ".join(f"`{c['asset_id']}` ({c['action']})" for c in contribs) or "—"
            triages = ", ".join(sorted({c.get("variant_triage", "") for c in contribs if c.get("variant_triage")})) or "—"
            lines.append(
                f"| `{p['display_name']}` | `{mod_rev}` | `{p.get('mode', '')}` | {detail} | `{triages}` | {p.get('last_updated_at', '')} |"
            )
        lines.append("")

    lines.extend(
        [
            "## 4. 按资产反向溯源（Kernel 清单与 920B 实测状态）",
            "",
            "| Kernel ID | 领域 | 来源项目 | 920B 真机状态 | 档位与典型加速比（相对基线档） |",
            "| --- | --- | --- | --- | --- |",
        ]
    )
    for kid in snap["kernels"]:
        a = doc["assets"].get(f"kernel:{kid}", {})
        origins = ", ".join(f"`{x}`" for x in (a.get("origin_projects") or [BASELINE_PROJECT_ID]))
        verified_by = a.get("verified_by_projects") or []
        if verified_by:
            origins += "（复用验证: " + ", ".join(f"`{x}`" for x in verified_by) + "）"
        hw = a.get("arm64_920b")
        if hw is None:
            hw_state = "待验收"
            tier_desc = "—"
        else:
            hw_state = "通过" if hw.get("verified") else "失败"
            parts: List[str] = []
            for t in hw.get("tiers") or []:
                if t.get("skipped"):
                    parts.append(f"`{t['tier']}`: 跳过")
                elif not t.get("diff_ok"):
                    parts.append(f"`{t['tier']}`: 失败")
                else:
                    sp = t.get("speedup_vs_scalar") or {}
                    best_k = "16384" if "16384" in sp else (sorted(sp.keys())[-1] if sp else "")
                    if best_k:
                        parts.append(f"`{t['tier']}`: {sp[best_k]}x")
                    else:
                        parts.append(f"`{t['tier']}`: 通过")
            tier_desc = "; ".join(parts) or "—"
        lines.append(f"| `{kid}` | `{a.get('domain', '') or '—'}` | {origins} | {hw_state} | {tier_desc} |")

    def _format_origins(akey: str) -> str:
        a = doc["assets"].get(akey, {})
        origins = ", ".join(f"`{x}`" for x in (a.get("origin_projects") or [BASELINE_PROJECT_ID]))
        verified_by = a.get("verified_by_projects") or []
        if verified_by:
            origins += "（复用验证: " + ", ".join(f"`{x}`" for x in verified_by) + "）"
        return origins

    def _asset_domain(akey: str, fallback: str = "") -> str:
        a = doc["assets"].get(akey, {})
        return a.get("domain") or fallback or "—"

    reg_raw = snap["raw_registry"]
    lines.extend(
        [
            "",
            f"## 5. 原语集与循环骨架溯源（原语 {len(snap['primitives'])} / 骨架 {len(snap['skeletons'])} / 范式 {len(snap['playbooks'])}）",
            "",
            "| 类型 | ID | 领域 | 来源项目 |",
            "| --- | --- | --- | --- |",
        ]
    )
    for pid in snap["primitives"]:
        pdoc = reg_raw["atoms"]["primitives"].get(pid, {})
        akey = f"primitive:{pid}"
        lines.append(
            f"| `primitive` | `{pid}` | `{_asset_domain(akey, pdoc.get('domain', ''))}` | {_format_origins(akey)} |"
        )
    for sid in snap["skeletons"]:
        odoc = reg_raw["operators"].get(sid, {})
        akey = f"skeleton:{sid}"
        lines.append(
            f"| `skeleton` | `{sid}` | `{_asset_domain(akey, odoc.get('domain', ''))}` | {_format_origins(akey)} |"
        )

    pb_items: List[str] = []
    for pbid in snap["playbooks"]:
        a = doc["assets"].get(f"playbook:{pbid}", {})
        origins = [x for x in (a.get("origin_projects") or []) if x != BASELINE_PROJECT_ID]
        if origins:
            pb_items.append(f"`{pbid}` (" + ", ".join(f"`{x}`" for x in origins) + ")")
        else:
            pb_items.append(f"`{pbid}`")
    lines.extend(
        [
            "",
            f"- 优化范式（{len(snap['playbooks'])}）：" + ", ".join(pb_items),
            "",
        ]
    )
    return "\n".join(lines)


def _save_and_render(target_skill: Path, doc_dir: Path, doc: Dict[str, Any]) -> None:
    _atomic_write_text(ledger_path(doc_dir), json.dumps(doc, indent=2, ensure_ascii=False) + "\n")
    _atomic_write_text(report_path(doc_dir), render_markdown(target_skill, doc))


def main() -> int:
    parser = argparse.ArgumentParser(description="Maintain go-kunpeng-migration asset provenance ledger and report.")
    parser.add_argument("--target-skill", type=Path, help="Path to go-kunpeng-migration root")
    parser.add_argument("--doc-dir", type=Path, help="Output doc directory (default: doc/source-migration/go-kunpeng-migration)")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("init-baseline", help="Initialize or sync baseline ledger and render Markdown report")
    sub.add_parser("render", help="Re-render Markdown report from current JSON ledger")

    p_rec = sub.add_parser("record-promotion", help="Record a promoted batch into provenance ledger")
    p_rec.add_argument("--batch-id", required=True)
    p_rec.add_argument("--items-json", type=Path, required=True)

    p_hw = sub.add_parser("record-hardware-audit", help="Record remote 920B hardware audit JSON into ledger")
    p_hw.add_argument("--report-json", type=Path, required=True)

    p_rb = sub.add_parser("rollback-batch", help="Rollback a batch from provenance ledger and re-render")
    p_rb.add_argument("--batch-id", required=True)

    args = parser.parse_args()
    try:
        target = target_bridge.resolve_target_skill(args.target_skill)
        doc_dir = resolve_doc_dir(target, args.doc_dir)
        if args.cmd in ("init-baseline", "render"):
            doc = load_or_init_ledger(target, doc_dir)
            _save_and_render(target, doc_dir, doc)
            print(
                json.dumps(
                    {
                        "ok": True,
                        "ledger": str(ledger_path(doc_dir)),
                        "report": str(report_path(doc_dir)),
                        "assets_tracked": len(doc["assets"]),
                        "projects_tracked": len(doc["projects"]),
                    },
                    indent=2,
                    ensure_ascii=False,
                )
            )
            return 0

        if args.cmd == "record-promotion":
            items = json.loads(args.items_json.read_text(encoding="utf-8"))
            res = record_promotion(target, doc_dir, args.batch_id, items)
            print(json.dumps(res, indent=2, ensure_ascii=False))
            return 0

        if args.cmd == "record-hardware-audit":
            hw = json.loads(args.report_json.read_text(encoding="utf-8"))
            res = record_hardware_audit(target, doc_dir, hw)
            print(json.dumps(res, indent=2, ensure_ascii=False))
            return 0

        if args.cmd == "rollback-batch":
            res = rollback_batch(target, doc_dir, args.batch_id)
            print(json.dumps(res, indent=2, ensure_ascii=False))
            return 0
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
