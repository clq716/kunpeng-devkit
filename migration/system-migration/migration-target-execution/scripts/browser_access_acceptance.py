#!/usr/bin/env python3
"""Validate browser-facing frontend access before final migration success.

This check intentionally does more than curl 127.0.0.1 or the target's own IP.
A target host can reach its own primary IP even while firewalld blocks remote clients.
For nginx-served frontend resources we therefore require all of:
  * the active nginx server block points at the deployed frontend path;
  * at least one matching HTTP/HTTPS listener is externally bound;
  * the served index body matches the deployed index.html;
  * when firewalld is active, the listener port/service is allowed in the active zone.

With --ensure-firewall, a missing firewalld rule may be added only after the existing
migration operation approval is re-verified. Every mutation is recorded in the report.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))
from migration_plan import load_json, migration_work_dir, require_valid_migration_plan  # noqa: E402


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def run(cmd: list[str], *, check: bool = False) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=check)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def write_report(work_dir: Path, payload: dict[str, Any]) -> tuple[Path, Path]:
    reports = work_dir / "reports"
    reports.mkdir(parents=True, exist_ok=True)
    json_path = reports / "browser-access-acceptance.json"
    md_path = reports / "browser-access-acceptance.md"
    json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    lines = [
        "# 浏览器外部访问验收",
        "",
        f"- 状态：**{payload.get('status')}**",
        f"- 目标主 IP：`{payload.get('primary_ip') or ''}`",
        f"- 生成时间：`{payload.get('generated_at')}`",
        "",
    ]
    for target in payload.get("targets") or []:
        lines += [
            f"## {target.get('application_id')} / {target.get('resource_id')}",
            "",
            f"- 前端目录：`{target.get('source_path')}`",
            f"- served_by：`{target.get('served_by')}`",
            f"- 结果：**{target.get('status')}**",
        ]
        if target.get("reason"):
            lines.append(f"- 原因：{target.get('reason')}")
        for endpoint in target.get("endpoints") or []:
            fw = endpoint.get("firewalld") or {}
            lines += [
                f"- URL：`{endpoint.get('url')}`",
                f"  - 外部监听：`{endpoint.get('externally_bound')}`",
                f"  - 本机内容校验：`{endpoint.get('localhost_content_match')}`",
                f"  - 主 IP 内容校验：`{endpoint.get('primary_ip_content_match')}`",
                f"  - firewalld：active=`{fw.get('active')}` zone=`{fw.get('zone')}` allowed=`{fw.get('allowed')}`",
            ]
    changes = payload.get("firewall_changes") or []
    lines += ["", "## 防火墙变更", ""]
    if changes:
        for item in changes:
            lines.append(f"- 已放行 `{item.get('port')}/tcp`，zone=`{item.get('zone')}`，永久规则并 reload。")
    else:
        lines.append("- 无。")
    notices = payload.get("user_notices") or []
    if notices:
        lines += ["", "## 必须向用户提示", ""] + [f"- {item}" for item in notices]
    md_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return json_path, md_path


def frontend_resources(plan: dict[str, Any]) -> list[dict[str, str]]:
    result: list[dict[str, str]] = []
    for app in (plan.get("route") or {}).get("application") or []:
        if not isinstance(app, dict):
            continue
        app_id = str(app.get("id") or app.get("name") or "application")
        for resource in app.get("frontend_resources") or []:
            if not isinstance(resource, dict):
                continue
            result.append({
                "application_id": app_id,
                "resource_id": str(resource.get("id") or "frontend"),
                "served_by": str(resource.get("served_by") or "").strip().lower(),
                "source_path": str(resource.get("source_path") or "").strip(),
            })
    return result


def nginx_server_blocks(text: str) -> list[str]:
    blocks: list[str] = []
    current: list[str] | None = None
    depth = 0
    for line in text.splitlines():
        stripped = line.strip()
        if current is None and re.match(r"^server\s*\{", stripped):
            current = [line]
            depth = line.count("{") - line.count("}")
            if depth <= 0:
                blocks.append("\n".join(current))
                current = None
            continue
        if current is not None:
            current.append(line)
            depth += line.count("{") - line.count("}")
            if depth <= 0:
                blocks.append("\n".join(current))
                current = None
    return blocks


def parse_listen(value: str, primary_ip: str) -> dict[str, Any] | None:
    tokens = value.strip().split()
    if not tokens:
        return None
    address = tokens[0]
    ssl = any(token.lower() == "ssl" for token in tokens[1:])
    host = "*"
    port_text = ""
    if address.isdigit():
        port_text = address
    elif address.startswith("[") and "]:" in address:
        host, port_text = address.rsplit(":", 1)
    elif ":" in address:
        host, port_text = address.rsplit(":", 1)
    else:
        return None
    try:
        port = int(port_text)
    except ValueError:
        return None
    host_norm = host.strip().lower()
    externally_bound = host_norm in {"*", "0.0.0.0", "[::]", "::"} or host == primary_ip
    return {
        "host": host,
        "port": port,
        "scheme": "https" if ssl or port == 443 else "http",
        "externally_bound": externally_bound,
    }


def nginx_endpoints(source_path: str, primary_ip: str) -> tuple[list[dict[str, Any]], str]:
    proc = run(["nginx", "-T"])
    if proc.returncode != 0:
        return [], f"nginx -T failed: {(proc.stderr or proc.stdout).strip()}"
    path = str(Path(source_path).resolve())
    matches: list[dict[str, Any]] = []
    for block in nginx_server_blocks(proc.stdout + "\n" + proc.stderr):
        roots = [m.group(1).strip().strip('"\'') for m in re.finditer(r"(?m)^\s*root\s+([^;]+);", block)]
        if not any(str(Path(root).resolve()) == path for root in roots if root.startswith("/")):
            continue
        for match in re.finditer(r"(?m)^\s*listen\s+([^;]+);", block):
            parsed = parse_listen(match.group(1), primary_ip)
            if parsed:
                matches.append(parsed)
    dedup: dict[tuple[str, int, str], dict[str, Any]] = {}
    for item in matches:
        dedup[(item["host"], item["port"], item["scheme"])] = item
    return list(dedup.values()), ""


def curl_body(url: str, host_header: str) -> dict[str, Any]:
    fd, name = tempfile.mkstemp(prefix="browser-accept-", suffix=".body")
    os.close(fd)
    try:
        cmd = ["curl", "-sS", "--max-time", "8", "-o", name, "-w", "%{http_code}", "-H", f"Host: {host_header}"]
        if url.startswith("https://"):
            cmd.append("-k")
        cmd.append(url)
        proc = run(cmd)
        body = Path(name).read_bytes() if Path(name).exists() else b""
        return {
            "ok": proc.returncode == 0 and proc.stdout.strip().isdigit() and 200 <= int(proc.stdout.strip()) < 400,
            "http_status": int(proc.stdout.strip()) if proc.stdout.strip().isdigit() else 0,
            "body_sha256": sha256_bytes(body),
            "error": proc.stderr.strip(),
        }
    finally:
        try:
            os.unlink(name)
        except OSError:
            pass


def interface_for_ip(primary_ip: str) -> str:
    proc = run(["ip", "-o", "addr", "show"])
    if proc.returncode != 0:
        return ""
    for line in proc.stdout.splitlines():
        if re.search(rf"\binet\s+{re.escape(primary_ip)}/", line):
            parts = line.split()
            if len(parts) >= 2:
                return parts[1]
    return ""


def firewalld_zone(primary_ip: str) -> str:
    iface = interface_for_ip(primary_ip)
    proc = run(["firewall-cmd", "--get-active-zones"])
    if proc.returncode == 0:
        zone = ""
        for line in proc.stdout.splitlines():
            if line and not line[0].isspace():
                zone = line.strip()
            elif zone and iface and "interfaces:" in line and iface in line.split(":", 1)[1].split():
                return zone
        if not iface:
            for line in proc.stdout.splitlines():
                if line and not line[0].isspace():
                    return line.strip()
    proc = run(["firewall-cmd", "--get-default-zone"])
    return proc.stdout.strip() if proc.returncode == 0 else ""


def firewalld_state(primary_ip: str, port: int, scheme: str) -> dict[str, Any]:
    active_proc = run(["systemctl", "is-active", "firewalld"])
    active = active_proc.returncode == 0 and active_proc.stdout.strip() == "active"
    state: dict[str, Any] = {"active": active, "zone": "", "allowed": True, "via": "not-active"}
    if not active:
        return state
    zone = firewalld_zone(primary_ip)
    state["zone"] = zone
    zone_arg = [f"--zone={zone}"] if zone else []
    port_query = run(["firewall-cmd", *zone_arg, f"--query-port={port}/tcp"])
    if port_query.returncode == 0:
        state.update({"allowed": True, "via": "port"})
        return state
    service = "https" if scheme == "https" else "http"
    svc_query = run(["firewall-cmd", *zone_arg, f"--query-service={service}"])
    state.update({"allowed": svc_query.returncode == 0, "via": "service" if svc_query.returncode == 0 else "blocked"})
    return state


def verify_approval(plan_path: Path) -> None:
    proc = run([sys.executable, str(SCRIPT_DIR / "migration_control.py"), "verify", "--migration-plan", str(plan_path)])
    if proc.returncode != 0:
        raise RuntimeError("firewall change refused because migration approval verification failed: " + (proc.stderr or proc.stdout).strip())


def ensure_firewalld_port(plan_path: Path, state: dict[str, Any], port: int) -> dict[str, Any]:
    verify_approval(plan_path)
    zone = str(state.get("zone") or "")
    zone_arg = [f"--zone={zone}"] if zone else []
    add = run(["firewall-cmd", "--permanent", *zone_arg, f"--add-port={port}/tcp"])
    if add.returncode != 0:
        raise RuntimeError("firewall-cmd add-port failed: " + (add.stderr or add.stdout).strip())
    reload_proc = run(["firewall-cmd", "--reload"])
    if reload_proc.returncode != 0:
        raise RuntimeError("firewall-cmd --reload failed: " + (reload_proc.stderr or reload_proc.stdout).strip())
    return {"zone": zone or "default", "port": port, "protocol": "tcp", "permanent": True, "reloaded": True}


def main() -> int:
    parser = argparse.ArgumentParser(description="Validate browser-facing frontend access")
    parser.add_argument("--migration-plan", required=True)
    parser.add_argument("--ensure-firewall", action="store_true", help="open a blocked firewalld listener port after approval verification")
    args = parser.parse_args()

    plan_path = Path(args.migration_plan).expanduser().resolve()
    plan = load_json(plan_path)
    require_valid_migration_plan(plan, phase="execution", plan_path=plan_path, check_files=True)
    work_dir = migration_work_dir(plan, create=True)
    resources = frontend_resources(plan)
    primary_ip = str((plan.get("target_environment") or {}).get("primary_ip") or "").strip()

    payload: dict[str, Any] = {
        "schema_version": "1.0",
        "generated_at": now(),
        "status": "SUCCESS",
        "primary_ip": primary_ip,
        "targets": [],
        "firewall_changes": [],
        "user_notices": [],
    }
    if not resources:
        payload.update({"status": "SKIPPED", "reason_code": "NO_FRONTEND_RESOURCES"})
        json_path, md_path = write_report(work_dir, payload)
        print(json.dumps({"status": payload["status"], "report": str(json_path), "markdown": str(md_path)}, ensure_ascii=False, indent=2))
        return 0
    if not primary_ip or primary_ip.lower() == "unknown":
        payload.update({"status": "FAILED", "reason_code": "PRIMARY_IP_REQUIRED"})
        json_path, md_path = write_report(work_dir, payload)
        print(json.dumps({"status": "FAILED", "report": str(json_path), "reason_code": payload["reason_code"]}, ensure_ascii=False, indent=2))
        return 2

    overall_ok = True
    for resource in resources:
        target: dict[str, Any] = {**resource, "status": "FAILED", "endpoints": []}
        source_path = resource["source_path"]
        served_by = resource["served_by"]
        if served_by != "nginx":
            target["reason"] = f"unsupported browser access provider: {served_by or 'empty'}"
            payload["targets"].append(target)
            overall_ok = False
            continue
        index_path = Path(source_path) / "index.html"
        if not index_path.is_file():
            target["reason"] = f"deployed index.html not found: {index_path}"
            payload["targets"].append(target)
            overall_ok = False
            continue
        expected_sha = sha256_bytes(index_path.read_bytes())
        target["expected_index_sha256"] = expected_sha
        endpoints, error = nginx_endpoints(source_path, primary_ip)
        if not endpoints:
            target["reason"] = error or "active nginx config has no server block rooted at the deployed frontend path"
            payload["targets"].append(target)
            overall_ok = False
            continue

        resource_ok = False
        for endpoint in endpoints:
            port = int(endpoint["port"])
            scheme = endpoint["scheme"]
            suffix = "" if (scheme == "http" and port == 80) or (scheme == "https" and port == 443) else f":{port}"
            local_url = f"{scheme}://127.0.0.1{suffix}/"
            primary_url = f"{scheme}://{primary_ip}{suffix}/"
            local = curl_body(local_url, primary_ip)
            primary = curl_body(primary_url, primary_ip)
            fw = firewalld_state(primary_ip, port, scheme)
            if fw["active"] and not fw["allowed"] and args.ensure_firewall and endpoint["externally_bound"] and local["body_sha256"] == expected_sha:
                try:
                    change = ensure_firewalld_port(plan_path, fw, port)
                    payload["firewall_changes"].append(change)
                    payload["user_notices"].append(
                        f"最终浏览器验收发现 firewalld 未放行 {port}/tcp，迁移流程已在 zone={change['zone']} 永久放行该端口并 reload；此变更必须在最终迁移结果中明确告知用户。"
                    )
                    fw = firewalld_state(primary_ip, port, scheme)
                except RuntimeError as exc:
                    endpoint["firewall_error"] = str(exc)
            endpoint_result = {
                **endpoint,
                "url": primary_url,
                "localhost_probe": local,
                "primary_ip_probe": primary,
                "localhost_content_match": local["ok"] and local["body_sha256"] == expected_sha,
                "primary_ip_content_match": primary["ok"] and primary["body_sha256"] == expected_sha,
                "firewalld": fw,
            }
            endpoint_result["status"] = "SUCCESS" if (
                endpoint_result["externally_bound"]
                and endpoint_result["localhost_content_match"]
                and endpoint_result["primary_ip_content_match"]
                and (not fw["active"] or fw["allowed"])
            ) else "FAILED"
            target["endpoints"].append(endpoint_result)
            if endpoint_result["status"] == "SUCCESS":
                resource_ok = True
        target["status"] = "SUCCESS" if resource_ok else "FAILED"
        if not resource_ok:
            target["reason"] = (
                "browser-facing acceptance requires migrated frontend content, an externally bound listener, "
                "and an allowed firewalld rule when firewalld is active; localhost or self-IP curl alone is insufficient"
            )
            overall_ok = False
        payload["targets"].append(target)

    payload["status"] = "SUCCESS" if overall_ok else "FAILED"
    if not overall_ok:
        payload["reason_code"] = "BROWSER_EXTERNAL_ACCESS_NOT_VERIFIED"
    json_path, md_path = write_report(work_dir, payload)
    print(json.dumps({
        "status": payload["status"],
        "reason_code": payload.get("reason_code"),
        "report": str(json_path),
        "markdown": str(md_path),
        "firewall_changes": payload["firewall_changes"],
        "user_notices": payload["user_notices"],
    }, ensure_ascii=False, indent=2))
    return 0 if overall_ok else 3


if __name__ == "__main__":
    raise SystemExit(main())
