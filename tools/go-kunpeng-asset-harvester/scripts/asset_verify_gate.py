#!/usr/bin/env python3
"""Five-gate quality verifier for candidate staging asset bundles.

Gates:
  1. Shadow Registry `asset_registry.py validate --strict` + sanitize_audit.py
  2. Full-tier compilation via c2plan9.py + `go tool asm`
  3. Host scalar PROT_NONE guard-page safety check
  4. Shadow Registry full routing collision regression (0 hijacks on existing ops)
  5. Optional/required remote Kunpeng 920B (SVE) real-hardware differential,
     PROT_NONE, and ABBA (including new-vs-old challenge for perf_tier_upgrade)

Python 3.9+ stdlib only.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import csv
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from typing import Any, Dict, List, Optional, Tuple

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))

import oracle_extractor  # noqa: E402
import remote_arm64_verify  # noqa: E402
import sanitize_audit  # noqa: E402
import target_bridge  # noqa: E402

NEGATIVE_ROUTING_PROBES = [
    {"go_name": "OrderItems"},
    {"go_name": "Standardize"},
    {"go_name": "HexDecode"},
    {"go_name": "ProcessRequest"},
    {"go_name": "FormatTimestamp"},
]


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def merge_isa_mapping_csv(base_csv: Path, delta_csv: Path) -> Tuple[int, int]:
    """Merge delta rows into base isa-mapping.csv deduplicating by row tuple."""
    existing_rows: List[List[str]] = []
    header: List[str] = []
    seen = set()

    if base_csv.is_file():
        with base_csv.open("r", encoding="utf-8-sig", newline="") as f:
            rows = list(csv.reader(f))
        if rows:
            header = rows[0]
            for r in rows[1:]:
                if any(cell.strip() for cell in r):
                    key = tuple(c.strip() for c in r[:2])
                    if key not in seen:
                        seen.add(key)
                        existing_rows.append(r)

    added = 0
    with delta_csv.open("r", encoding="utf-8-sig", newline="") as f:
        drows = list(csv.reader(f))
    if not drows:
        return 0, len(existing_rows)

    start_idx = 0
    if header and [c.strip().lower() for c in drows[0][:2]] == [c.strip().lower() for c in header[:2]]:
        start_idx = 1
    elif not header:
        header = drows[0]
        start_idx = 1

    for r in drows[start_idx:]:
        if not any(cell.strip() for cell in r):
            continue
        key = tuple(c.strip() for c in r[:2])
        if key not in seen:
            seen.add(key)
            existing_rows.append(r)
            added += 1

    base_csv.parent.mkdir(parents=True, exist_ok=True)
    with base_csv.open("w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        if header:
            w.writerow(header)
        w.writerows(existing_rows)
    return added, len(existing_rows)


def merge_playbooks_index(base_idx: Path, delta_idx: Path) -> int:
    base_doc = json.loads(base_idx.read_text(encoding="utf-8")) if base_idx.is_file() else {"playbooks": []}
    delta_doc = json.loads(delta_idx.read_text(encoding="utf-8"))
    by_id = {p["id"]: p for p in base_doc.get("playbooks", []) if isinstance(p, dict) and p.get("id")}
    added = 0
    for pb in delta_doc.get("playbooks", []):
        if isinstance(pb, dict) and pb.get("id"):
            if pb["id"] not in by_id:
                added += 1
            by_id[pb["id"]] = pb
    base_doc["playbooks"] = [by_id[k] for k in sorted(by_id.keys())]
    base_idx.parent.mkdir(parents=True, exist_ok=True)
    base_idx.write_text(json.dumps(base_doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return added


def overlay_payload_onto_assets(payload_dir: Path, dst_assets: Path) -> List[str]:
    """Overlay payload files onto an assets/plan9-arm64 copy cleanly."""
    touched: List[str] = []
    for src in sorted(p for p in payload_dir.rglob("*") if p.is_file()):
        rel = src.relative_to(payload_dir).as_posix()
        dst = dst_assets / rel
        if rel == "atoms/isa-mapping.csv":
            merge_isa_mapping_csv(dst, src)
        elif rel == "optimizations/playbooks/index.json":
            merge_playbooks_index(dst, src)
        else:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
        touched.append(rel)
    return touched


FAST_PATH, REFERENCE_ONLY = "fast-path", "reference-only"


def upsert_json_line(path: Path, anchor: str, key: str, value: Any) -> None:
    """按行插入或替换一个顶层键，保留文件原有排版、缩进与换行符。"""
    raw = path.read_bytes()
    crlf = b"\r\n" in raw
    lines = raw.decode("utf-8").replace("\r\n", "\n").split("\n")
    first = next((re.match(r'^(\s*)"', line) for line in lines if line.lstrip().startswith('"')), None)
    if not first:
        raise ValueError(f"{path}: no top-level JSON key line")
    indent = first.group(1)
    literal = f'{indent}"{key}": {json.dumps(value, ensure_ascii=False)}'
    pattern = re.compile(rf'^{re.escape(indent)}"{re.escape(key)}":.*$')
    existing = next((i for i, line in enumerate(lines) if pattern.match(line)), None)
    if existing is not None:
        lines[existing] = literal + ("," if lines[existing].rstrip().endswith(",") else "")
    else:
        at = next((i for i, line in enumerate(lines) if line.startswith(f'{indent}"{anchor}":')), None)
        if at is None:
            raise ValueError(f"{path}: top-level `{anchor}` line not found")
        last = not lines[at].rstrip().endswith(",")
        if last:
            lines[at] = lines[at].rstrip() + ","
        lines.insert(at + 1, literal + ("" if last else ","))
    text = "\n".join(lines)
    path.write_bytes((text.replace("\n", "\r\n") if crlf else text).encode("utf-8"))


def stamp_tier_roles(asset_reg_mod: Any, operator_files: List[Path]) -> Dict[str, str]:
    """给负载里的算子与对应 meta.json 盖上分层角色，返回 {算子 ID: 角色}。

    角色由目标 Skill 的同一条规则推出（实现了且带可机检适用性才是 fast-path），作者不必手填；
    晋升时 promoter 再按路由样例与远端实测把不够格的降为 reference-only。
    """
    roles: Dict[str, str] = {}
    for path in operator_files:
        doc = json.loads(path.read_text(encoding="utf-8"))
        role = asset_reg_mod.derived_tier_role(doc)
        upsert_json_line(path, "domain", "tier_role", role)
        ref = doc.get("optimization_ref")
        meta = path.parent.parent / ref / "meta.json" if ref else None
        if meta and meta.is_file():
            upsert_json_line(meta, "operator_id", "tier_role", role)
        roles[path.stem] = role
    return roles


def _reference_ids(result: Dict[str, Any]) -> List[str]:
    """匹配结果里的参考清单；目标 Skill 的登记表还没有分层时退化为候选里的内核与骨架。"""
    references = result.get("references")
    if references is None:
        references = [
            item for item in result.get("candidates") or []
            if item.get("kind") in ("kernel", "skeleton") and item.get("applicability") != "incompatible"
        ]
    return [str(item["id"]) for item in references]


def _synthesize_probe_for_operator(op_doc: Dict[str, Any]) -> Dict[str, Any]:
    rules = op_doc.get("match_rules") or {}
    go_sig = op_doc.get("go_sig") or ""
    go_name = ""
    if go_sig:
        try:
            go_name = oracle_extractor.parse_go_sig(go_sig)["name"]
        except Exception:
            go_name = ""
    if not go_name:
        tokens = rules.get("name_tokens") or []
        req_all = rules.get("require_all_tokens") or []
        if tokens:
            go_name = tokens[0]
        elif req_all and isinstance(req_all[0], list):
            go_name = "".join(req_all[0])
        else:
            go_name = op_doc["id"].replace("-", "")

    # The registry only marks a kernel as directly usable when its Go signature is compatible,
    # so every synthesized probe carries the operator's declared signature.
    probe: Dict[str, Any] = {"go_name": go_name, "symbol": go_name, "go_sig": go_sig}
    if rules.get("isa_tags_any"):
        probe["isa_tags"] = [rules["isa_tags_any"][0]]
    if rules.get("amd64_signals_any"):
        probe["amd64_signals"] = [rules["amd64_signals_any"][0]]
    if rules.get("opcodes_any"):
        probe["opcodes"] = [rules["opcodes_any"][0]]
    mc = rules.get("magic_constants") or {}
    if isinstance(mc, dict) and mc:
        val, meaning = next(iter(mc.items()))
        probe["magic_constants"] = [{"value": val, "meaning": meaning}]
    if op_doc.get("family") == "skeleton":
        probe["natural_loop_count"] = 2
        probe["instruction_count"] = 80
    # Applicability also reads the control-flow and memory profile of a plausible function.
    contract = op_doc.get("semantic_contract") or {}
    read_only = contract.get("effects") in ("read-only", "no-memory-writes")
    probe.update(
        {
            "natural_loop_count": 2,
            "instruction_count": 80,
            "mem_pattern": "read-only-indexed" if read_only else "read-write-indexed",
            "memory_widths": [8, 16, 32, 64, 128, 256],
            "indexed_memory": True,
            "has_early_exit": True,
        }
    )
    return probe


def _run_routing_collision_gate(
    asset_reg_mod: Any,
    base_assets: Path,
    shadow_assets: Path,
    staging_dir: Path,
) -> Dict[str, Any]:
    base_reg = asset_reg_mod.load_registry(base_assets)
    shadow_reg = asset_reg_mod.load_registry(shadow_assets)

    payload_ops_dir = staging_dir / "payload" / "operators"
    modified_op_ids = {p.stem for p in payload_ops_dir.glob("*.json")} if payload_ops_dir.is_dir() else set()

    hijacks: List[Dict[str, Any]] = []
    checked_existing = 0

    for oid, odoc in sorted(base_reg["operators"].items()):
        if odoc.get("optimization_status") != "implemented":
            continue
        if oid in modified_op_ids:
            continue
        probe = _synthesize_probe_for_operator(odoc)
        reference_only = asset_reg_mod.tier_role(odoc) != FAST_PATH
        before = asset_reg_mod.match_function(probe, base_reg)
        if reference_only:
            # 参考层资产不会被选为 matched_operator：以它出现在参考清单里为准，被挤掉或被别的算子直出都算抢占。
            if oid not in _reference_ids(before):
                continue
        elif before.get("matched_operator") != oid:
            # Skip operators whose synthetic probe doesn't deterministically match even in baseline
            continue
        checked_existing += 1
        after = asset_reg_mod.match_function(probe, shadow_reg)
        if reference_only:
            hijacked = oid not in _reference_ids(after) or after.get("fast_path") is True
        else:
            hijacked = after.get("matched_operator") != oid or after.get("migration_route") != before.get("migration_route")
        if hijacked:
            hijacks.append(
                {
                    "existing_operator": oid,
                    "probe": probe,
                    "before": before.get("matched_operator"),
                    "after": after.get("matched_operator"),
                    "before_route": before.get("migration_route"),
                    "after_route": after.get("migration_route"),
                }
            )

    manifest_path = staging_dir / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8")) if manifest_path.is_file() else {}
    custom_cases = manifest.get("routing_test_cases") or []
    negatives = [case["probe"] for case in custom_cases if "expected_operator" in case and case["expected_operator"] is None]
    neg_failures: List[Dict[str, Any]] = []
    for np in [*NEGATIVE_ROUTING_PROBES, *negatives]:
        res = asset_reg_mod.match_function(np, shadow_reg)
        if res.get("fast_path") is True or res.get("matched_standard_kernel") is not None:
            neg_failures.append({"probe": np, "matched": res.get("matched_operator")})

    new_op_failures: List[Dict[str, Any]] = []

    for oid in sorted(modified_op_ids):
        odoc = shadow_reg["operators"].get(oid)
        if not odoc or odoc.get("optimization_status") != "implemented":
            continue
        probes_for_op = [c for c in custom_cases if c.get("expected_operator") == oid]
        if not probes_for_op:
            probes_for_op = [{"probe": _synthesize_probe_for_operator(odoc), "expected_operator": oid}]
        for case in probes_for_op:
            pr = case.get("probe", case)
            res = asset_reg_mod.match_function(pr, shadow_reg)
            # 参考层算子以被召回为准；直出层仍以被选中为准。
            hit = oid in _reference_ids(res) if asset_reg_mod.tier_role(odoc) != FAST_PATH else res.get("matched_operator") == oid
            if not hit:
                new_op_failures.append(
                    {"expected": oid, "probe": pr, "got": res.get("matched_operator"), "route": res.get("migration_route")}
                )

    ok = not hijacks and not neg_failures and not new_op_failures
    # 每个算子的路由样例数：正例是期望命中它的用例，负例是期望不命中任何算子的用例（整批共用）。
    routing_samples = {
        oid: {
            "positive": sum(1 for case in custom_cases if case.get("expected_operator") == oid),
            "negative": len(negatives),
        }
        for oid in sorted(modified_op_ids)
    }
    return {
        "ok": ok,
        "checked_existing_operators": checked_existing,
        "hijacks": hijacks,
        "negative_probe_failures": neg_failures,
        "new_operator_failures": new_op_failures,
        "routing_samples": routing_samples,
    }


def _evaluate_upgrade_abba(remote_res: Dict[str, Any], allow_tie: bool = False) -> Tuple[bool, List[str]]:
    """Enforce new-vs-old ABBA win criteria for perf_tier_upgrade candidates."""
    reasons: List[str] = []
    any_speedup_checked = False
    any_clear_win = False
    for k in remote_res.get("kernels") or []:
        for t in k.get("tiers") or []:
            sp = t.get("speedup_vs_scalar") or {}
            for key, ratio in sp.items():
                if not key.startswith("vs_old_"):
                    continue
                any_speedup_checked = True
                if ratio < 0.97:
                    reasons.append(f"{k['kernel_id']}/{t['tier']} regressed vs old at {key}: {ratio}x (< 0.97)")
                if ratio >= 1.03:
                    any_clear_win = True
    if any_speedup_checked and not any_clear_win and not allow_tie:
        reasons.append("perf_tier_upgrade showed no >= 1.03x speedup over existing tier on 920B")
    return len(reasons) == 0, reasons


HEADER_CHECK_MARCHES = (
    ("baseline", "armv8-a"),
    ("full_920b", "armv8-a+crc+crypto+dotprod+sve"),
)


def _compile_header_freestanding(
    header_path: Path,
    rel_label: str,
    include_dirs: List[Path],
    clang_bin: Optional[str],
    work_tmp: Path,
    manifest_json: Optional[Path] = None,
) -> Dict[str, Any]:
    """Compile a skeleton or primitive header under both armv8-a and full 920B ISA profiles."""
    if not clang_bin:
        return {"header": rel_label, "ok": False, "profiles": [], "errors": ["clang not found on host"]}
    errors: List[str] = []
    profiles: List[Dict[str, Any]] = []

    if manifest_json and manifest_json.is_file():
        try:
            mdoc = json.loads(manifest_json.read_text(encoding="utf-8"))
            hdr_text = header_path.read_text(encoding="utf-8", errors="ignore")
            for fn in mdoc.get("functions") or []:
                fname = fn.get("name") if isinstance(fn, dict) else None
                if fname and not re.search(rf"\b{re.escape(fname)}\b", hdr_text):
                    errors.append(
                        f"manifest {manifest_json.name} declares function '{fname}' not found in {header_path.name}"
                    )
        except Exception as exc:
            errors.append(f"failed to check primitive manifest {manifest_json.name}: {exc}")

    safe_tag = re.sub(r"[^A-Za-z0-9_]+", "_", rel_label)
    for prof_name, march in HEADER_CHECK_MARCHES:
        probe_c = work_tmp / f"hdr_{safe_tag}_{prof_name}.c"
        probe_o = work_tmp / f"hdr_{safe_tag}_{prof_name}.o"
        probe_c.write_text(
            f'#include "{header_path.resolve()}"\nint kp_hdr_probe(void) {{ return 0; }}\n',
            encoding="utf-8",
        )
        cmd = [
            clang_bin,
            "--target=aarch64-linux-gnu",
            f"-march={march}",
            "-O2",
            "-ffreestanding",
            "-fno-builtin",
            "-femit-all-decls",
            "-Wall",
            "-Wextra",
            "-Werror=implicit-function-declaration",
            "-Wno-unused-function",
            "-Wno-unused-parameter",
        ]
        for inc in include_dirs:
            if inc.is_dir():
                cmd.append(f"-I{inc.resolve()}")
        cmd.extend(["-c", str(probe_c), "-o", str(probe_o)])
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=60)
        ok_p = proc.returncode == 0
        if not ok_p:
            errors.append(f"[{prof_name} -march={march}] {proc.stderr.strip()[-600:]}")
        profiles.append({"profile": prof_name, "march": march, "ok": ok_p})

    return {
        "header": rel_label,
        "ok": len(errors) == 0,
        "profiles": profiles,
        "errors": errors,
    }


def _run_local_gates(
    staging_dir: Path,
    target_skill: Path,
    work_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    staging_dir = staging_dir.resolve()
    payload_dir = staging_dir / "payload"
    manifest_file = staging_dir / "manifest.json"
    manifest = json.loads(manifest_file.read_text(encoding="utf-8")) if manifest_file.is_file() else {}
    base_assets = target_bridge.target_assets_dir(target_skill)
    asset_reg_mod = target_bridge.import_asset_registry(target_skill)

    gates: Dict[str, Any] = {}
    with tempfile.TemporaryDirectory(prefix="kp_shadow_gate_") as td:
        td_path = Path(td)
        shadow_assets = td_path / "plan9-arm64"
        shutil.copytree(base_assets, shadow_assets)
        touched = overlay_payload_onto_assets(payload_dir, shadow_assets)
        stamped = stamp_tier_roles(
            asset_reg_mod, [shadow_assets / rel for rel in touched if rel.startswith("operators/") and rel.endswith(".json")]
        )

        # Gate 1: Shadow Registry validate --strict + sanitize audit
        val_res = target_bridge.run_asset_validate(target_skill, assets_dir=shadow_assets, strict=True)
        san_res = sanitize_audit.audit_payload(staging_dir, work_dir=work_dir)
        gates["gate1_schema_and_sanitize"] = {
            "ok": bool(val_res.get("ok") and san_res.get("ok")),
            "validate": val_res,
            "sanitize": san_res,
            "tier_roles": stamped,
        }

        # Gate 2: Compile all candidate kernel tiers (c2plan9 + go tool asm) AND
        # all candidate skeleton / primitive headers (dual-profile Clang aarch64 freestanding)
        compile_results: List[Dict[str, Any]] = []
        header_results: List[Dict[str, Any]] = []
        compile_ok = True
        kroot = payload_dir / "optimizations" / "kernels"
        sroot = payload_dir / "optimizations" / "skeletons"
        proot = payload_dir / "atoms" / "primitives"
        inc_dirs = [shadow_assets / "atoms" / "primitives"]
        clang_bin = target_bridge.find_clang_binary()
        has_kernels = False
        if kroot.is_dir():
            out_asm_dir = td_path / "compiled_s"
            out_asm_dir.mkdir(parents=True, exist_ok=True)
            for kdir in sorted(p for p in kroot.iterdir() if p.is_dir()):
                meta_path = kdir / "meta.json"
                if not meta_path.is_file():
                    continue
                has_kernels = True
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                for tname, tinfo in meta["tiers"].items():
                    src = kdir / tinfo["src"]
                    out_s = out_asm_dir / f"{meta['id']}_{tname}_arm64.s"
                    cres = target_bridge.run_c2plan9(
                        target_skill=target_skill,
                        src_path=src,
                        out_path=out_s,
                        go_sig=meta["go_sig"],
                        march=tinfo["march"],
                        include_dirs=inc_dirs,
                        no_vectorize=bool(tinfo.get("no_vectorize", False)),
                    )
                    ok_i = bool(cres.get("ok"))
                    if not ok_i:
                        compile_ok = False
                    compile_results.append(
                        {
                            "kernel_id": meta["id"],
                            "tier": tname,
                            "ok": ok_i,
                            "go_asm_verified": cres.get("go_asm_verified"),
                            "error": cres.get("error") or cres.get("stderr"),
                        }
                    )

        hdr_tmp = td_path / "header_checks"
        hdr_tmp.mkdir(parents=True, exist_ok=True)
        if proot.is_dir():
            for hfile in sorted(proot.glob("*.h")):
                rel_h = hfile.relative_to(payload_dir).as_posix()
                shadow_h = shadow_assets / rel_h
                shadow_json = shadow_h.with_suffix(".json")
                hres = _compile_header_freestanding(
                    header_path=shadow_h,
                    rel_label=rel_h,
                    include_dirs=inc_dirs,
                    clang_bin=clang_bin,
                    work_tmp=hdr_tmp,
                    manifest_json=shadow_json if shadow_json.is_file() else None,
                )
                if not hres["ok"]:
                    compile_ok = False
                header_results.append(hres)
        if sroot.is_dir():
            for sdir in sorted(p for p in sroot.iterdir() if p.is_dir()):
                meta_path = sdir / "meta.json"
                hdr_name = "skeleton.h"
                if meta_path.is_file():
                    try:
                        smeta = json.loads(meta_path.read_text(encoding="utf-8"))
                        hdr_name = smeta.get("header") or "skeleton.h"
                    except Exception:
                        pass
                hdr_file = sdir / hdr_name
                if not hdr_file.is_file():
                    compile_ok = False
                    header_results.append(
                        {
                            "header": f"optimizations/skeletons/{sdir.name}/{hdr_name}",
                            "ok": False,
                            "profiles": [],
                            "errors": [f"Missing skeleton header file: {hdr_name}"],
                        }
                    )
                    continue
                rel_h = hdr_file.relative_to(payload_dir).as_posix()
                shadow_h = shadow_assets / rel_h
                hres = _compile_header_freestanding(
                    header_path=shadow_h,
                    rel_label=rel_h,
                    include_dirs=inc_dirs + [shadow_h.parent],
                    clang_bin=clang_bin,
                    work_tmp=hdr_tmp,
                )
                if not hres["ok"]:
                    compile_ok = False
                header_results.append(hres)

        gates["gate2_compile_all_tiers"] = {
            "ok": compile_ok,
            "tier_count": len(compile_results),
            "tiers": compile_results,
            "header_count": len(header_results),
            "headers": header_results,
        }

        # Gate 3: Host scalar PROT_NONE guard-page check
        guard_results: List[Dict[str, Any]] = []
        guard_ok = True
        if kroot.is_dir():
            for kdir in sorted(p for p in kroot.iterdir() if p.is_dir()):
                meta = json.loads((kdir / "meta.json").read_text(encoding="utf-8"))
                scalar_tier = (meta.get("tiers") or {}).get("scalar")
                if not scalar_tier:
                    continue
                gres = oracle_extractor.run_host_scalar_guard_check(
                    scalar_c=kdir / scalar_tier["src"],
                    go_sig=meta["go_sig"],
                    include_dirs=inc_dirs,
                )
                if not gres.get("ok"):
                    guard_ok = False
                guard_results.append({"kernel_id": meta["id"], **gres})
        gates["gate3_host_scalar_guard"] = {
            "ok": guard_ok,
            "checked_kernels": len(guard_results),
            "results": guard_results,
        }

        # Gate 4: Shadow Registry routing collision regression
        if val_res.get("ok"):
            gates["gate4_routing_collision"] = _run_routing_collision_gate(
                asset_reg_mod, base_assets, shadow_assets, staging_dir
            )
        else:
            gates["gate4_routing_collision"] = {
                "ok": False,
                "skipped_reason": "Gate 1 schema validation failed",
            }

    local_gates_ok = all(
        gates[k]["ok"]
        for k in (
            "gate1_schema_and_sanitize",
            "gate2_compile_all_tiers",
            "gate3_host_scalar_guard",
            "gate4_routing_collision",
        )
    )
    return {
        "staging_dir": str(staging_dir),
        "asset_id": manifest.get("asset_id") or staging_dir.name,
        "variant_triage": manifest.get("variant_triage"),
        "has_kernels": has_kernels,
        "touched_payload_files": touched,
        "local_gates_ok": local_gates_ok,
        "gates": gates,
    }


def _finalize_and_write_report(local_res: Dict[str, Any], gate5: Dict[str, Any]) -> Dict[str, Any]:
    gates = dict(local_res["gates"])
    gates["gate5_remote_920b"] = gate5
    overall_ok = bool(local_res["local_gates_ok"] and gate5.get("ok"))
    report = {
        "schema_version": 1,
        "verified_at": _utc_now(),
        "staging_dir": local_res["staging_dir"],
        "asset_id": local_res["asset_id"],
        "has_kernels": local_res["has_kernels"],
        "touched_payload_files": local_res["touched_payload_files"],
        "local_gates_ok": local_res["local_gates_ok"],
        "arm64_runtime_verified": bool(gate5.get("arm64_runtime_verified")),
        "ok": overall_ok,
        "gates": gates,
    }
    (Path(local_res["staging_dir"]) / "verify_report.json").write_text(
        json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    return report


def run_all_gates(
    staging_dir: Path,
    target_skill: Path,
    work_dir: Optional[Path] = None,
    arm64_host: Optional[str] = None,
    ssh_key: Optional[str] = None,
    skip_remote: bool = False,
    allow_tie: bool = False,
) -> Dict[str, Any]:
    local_res = _run_local_gates(staging_dir, target_skill, work_dir=work_dir)
    host = (arm64_host or os.environ.get("KP_ARM64_HOST", "")).strip()

    if not local_res["has_kernels"]:
        gate5: Dict[str, Any] = {
            "ok": True,
            "executed": False,
            "not_applicable": True,
            "arm64_runtime_verified": False,
            "reason": "bundle contains no standalone kernels (headers/contracts verified in Gates 1-4)",
        }
    elif skip_remote or not host:
        gate5 = {
            "ok": True,
            "executed": False,
            "not_applicable": False,
            "arm64_runtime_verified": False,
            "reason": "remote host not configured or --skip-remote set",
        }
    else:
        rem = remote_arm64_verify.run_verify(
            target_skill=target_skill,
            staging_dir=staging_dir,
            arm64_host=host,
            ssh_key=ssh_key,
        )
        rem_ok = bool(rem.get("ok"))
        upgrade_reasons: List[str] = []
        if rem_ok and local_res.get("variant_triage") == "perf_tier_upgrade":
            upg_ok, upgrade_reasons = _evaluate_upgrade_abba(rem, allow_tie=allow_tie)
            if not upg_ok:
                rem_ok = False
        gate5 = {
            "ok": rem_ok,
            "executed": True,
            "not_applicable": False,
            "arm64_runtime_verified": bool(rem_ok and (rem.get("arm64_runtime_verified") or rem.get("skipped"))),
            "upgrade_abba_errors": upgrade_reasons,
            "details": rem,
        }

    return _finalize_and_write_report(local_res, gate5)


def run_batch_gates(
    work_dir: Path,
    target_skill: Path,
    staging_dirs: Optional[List[Path]] = None,
    arm64_host: Optional[str] = None,
    ssh_key: Optional[str] = None,
    skip_remote: bool = False,
    allow_tie: bool = False,
    workers: int = 4,
) -> Dict[str, Any]:
    """Run local Gates 1-4 in parallel, then bundle eligible kernels into 1 remote 920B run."""
    work_dir = work_dir.resolve()
    if staging_dirs:
        bundles = [p.resolve() for p in staging_dirs]
    else:
        st_root = work_dir / "staging"
        bundles = (
            [
                p
                for p in sorted(st_root.iterdir())
                if p.is_dir() and p.name != "rejected" and not p.name.startswith("_") and (p / "payload").is_dir()
            ]
            if st_root.is_dir()
            else []
        )

    if not bundles:
        return {"ok": True, "work_dir": str(work_dir), "total": 0, "passed": 0, "failed": 0, "remote_batch_executed": False, "bundles": []}

    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        local_results = list(pool.map(lambda b: _run_local_gates(b, target_skill, work_dir=work_dir), bundles))

    host = (arm64_host or os.environ.get("KP_ARM64_HOST", "")).strip()
    kernel_bundles = [r for r in local_results if r["local_gates_ok"] and r["has_kernels"]]

    remote_batch: Optional[Dict[str, Any]] = None
    remote_batch_executed = False
    if kernel_bundles and not skip_remote and host:
        remote_batch_executed = True
        remote_batch = remote_arm64_verify.run_verify(
            target_skill=target_skill,
            staging_dirs=[Path(r["staging_dir"]) for r in kernel_bundles],
            arm64_host=host,
            ssh_key=ssh_key,
            workers=max(4, workers),
        )

    final_reports: List[Dict[str, Any]] = []
    for lr in local_results:
        if not lr["local_gates_ok"]:
            g5: Dict[str, Any] = {
                "ok": False,
                "executed": False,
                "not_applicable": not lr["has_kernels"],
                "arm64_runtime_verified": False,
                "reason": "skipped_due_to_local_failure",
            }
        elif not lr["has_kernels"]:
            g5 = {
                "ok": True,
                "executed": False,
                "not_applicable": True,
                "arm64_runtime_verified": False,
                "reason": "bundle contains no standalone kernels (headers/contracts verified in Gates 1-4)",
            }
        elif skip_remote or not host:
            g5 = {
                "ok": True,
                "executed": False,
                "not_applicable": False,
                "arm64_runtime_verified": False,
                "reason": "remote host not configured or --skip-remote set",
            }
        else:
            assert remote_batch is not None
            matched_k = [
                k for k in (remote_batch.get("kernels") or []) if k.get("staging_dir") == lr["staging_dir"]
            ]
            if matched_k:
                all_k_ok = all(bool(k.get("ok")) for k in matched_k)
                slice_details = {
                    "ok": all_k_ok and bool(remote_batch.get("remote_arch_verified")),
                    "arch": remote_batch.get("arch", "arm64"),
                    "cpu_features": remote_batch.get("cpu_features") or [],
                    "kernel_count": len(matched_k),
                    "passed": sum(1 for k in matched_k if k.get("ok")),
                    "failed": sum(1 for k in matched_k if not k.get("ok")),
                    "kernels": matched_k,
                    "verified_at": remote_batch.get("verified_at"),
                    "remote_arch_verified": bool(remote_batch.get("remote_arch_verified")),
                    "batched_remote_run": True,
                }
                rem_ok = bool(slice_details["ok"])
                upgrade_reasons: List[str] = []
                if rem_ok and lr.get("variant_triage") == "perf_tier_upgrade":
                    upg_ok, upgrade_reasons = _evaluate_upgrade_abba(slice_details, allow_tie=allow_tie)
                    if not upg_ok:
                        rem_ok = False
                g5 = {
                    "ok": rem_ok,
                    "executed": True,
                    "not_applicable": False,
                    "arm64_runtime_verified": rem_ok,
                    "upgrade_abba_errors": upgrade_reasons,
                    "details": slice_details,
                }
            else:
                g5 = {
                    "ok": False,
                    "executed": True,
                    "not_applicable": False,
                    "arm64_runtime_verified": False,
                    "details": remote_batch,
                }
        final_reports.append(_finalize_and_write_report(lr, g5))

    passed_n = sum(1 for r in final_reports if r["ok"])
    failed_n = len(final_reports) - passed_n
    return {
        "ok": failed_n == 0,
        "work_dir": str(work_dir),
        "total": len(final_reports),
        "passed": passed_n,
        "failed": failed_n,
        "remote_batch_executed": remote_batch_executed,
        "bundles": [
            {
                "asset_id": r["asset_id"],
                "staging_dir": r["staging_dir"],
                "ok": r["ok"],
                "local_gates_ok": r["local_gates_ok"],
                "has_kernels": r["has_kernels"],
                "arm64_runtime_verified": r["arm64_runtime_verified"],
            }
            for r in final_reports
        ],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Run 5 quality gates on a staging asset bundle or whole batch.")
    mode_grp = parser.add_mutually_exclusive_group(required=True)
    mode_grp.add_argument("--staging-dir", type=Path, help="Single candidate staging bundle directory")
    mode_grp.add_argument("--batch-work-dir", type=Path, help="Harvester work dir; verifies all staging/* bundles in batch")
    parser.add_argument("--target-skill", type=Path, help="Path to go-kunpeng-migration root")
    parser.add_argument("--work-dir", type=Path, help="Harvester work dir (for dynamic repo blacklist)")
    parser.add_argument("--arm64-host", help="Remote Kunpeng 920B SSH host (or KP_ARM64_HOST)")
    parser.add_argument("--ssh-key", help="SSH private key path (or KP_ARM64_SSH_KEY)")
    parser.add_argument("--skip-remote", action="store_true", help="Skip Gate 5 remote 920B execution")
    parser.add_argument("--allow-tie", action="store_true", help="Allow perf_tier_upgrade with tie speedup")
    parser.add_argument("--workers", type=int, default=4, help="Concurrent local gate workers in batch mode")
    args = parser.parse_args()

    try:
        target = target_bridge.resolve_target_skill(args.target_skill)
        if args.batch_work_dir:
            report = run_batch_gates(
                work_dir=args.batch_work_dir,
                target_skill=target,
                arm64_host=args.arm64_host,
                ssh_key=args.ssh_key,
                skip_remote=args.skip_remote,
                allow_tie=args.allow_tie,
                workers=args.workers,
            )
        else:
            report = run_all_gates(
                staging_dir=args.staging_dir,
                target_skill=target,
                work_dir=args.work_dir,
                arm64_host=args.arm64_host,
                ssh_key=args.ssh_key,
                skip_remote=args.skip_remote,
                allow_tie=args.allow_tie,
            )
        print(json.dumps(report, indent=2, ensure_ascii=False))
        return 0 if report["ok"] else 1
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
