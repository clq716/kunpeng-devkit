#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""采集批量预检的网络探测证据，生成控制器 `_preflight_network_evidence` 接受的合规 JSON。

按 SKILL.md「启动门禁检查」和配置模板的 probe_evidence 契约，在指定环境执行真实探测：
- test：用实际测试镜像在指定网络模式运行非特权容器，真实 TCP 连接成功后输出 PREFLIGHT_TCP_OK 标记；
- build：在等效 Buildx Builder 中以 --no-cache 构建最小探测镜像（FROM 本地基础镜像）；
- image_pull：实际 docker pull 目标镜像（端点从镜像引用自动推导）。

成功后打印可直接粘贴到 preflight.probe_evidence 的条目；失败时输出原始日志并以非零退出。
端点解析与 image_pull 端点推导复用 batch_migrate 的实现，确保与控制器校验一致。

用法示例：
  python3 scripts/probe_evidence.py --evidence-dir <run-dir>/preflight-evidence \
      --task-id task-1 --environment test --endpoint build.example.internal:8443 --image my/test:1
  python3 ... --environment build --endpoint build.example.internal:8443 --base-image ubuntu:22.04 [--builder <名>]
  python3 ... --environment image_pull --reference dockerproxy.net/library/ubuntu:22.04
"""
import argparse
import json
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import batch_migrate  # noqa: E402  复用端点解析与校验，保证证据与控制器契约一致


def _marker_ok(output: str, endpoint: str) -> bool:
    marker = r"(?<!\w)PREFLIGHT_TCP_OK[ \t]+" + re.escape(endpoint) + r"(?=$|\s)"
    return bool(re.search(marker, output, re.MULTILINE))


def _pull_status_ok(output: str, reference: str) -> bool:
    return bool(re.search(r"(?im)^Status: (?:Downloaded newer image|Image is up to date) for " + re.escape(reference) + r"\s*$", output))


def _probe_chain(host: str, port: int) -> str:
    """POSIX sh 探测链：bash /dev/tcp、python3、nc 依次回退，成功后才输出标记。"""
    return ("( bash -c 'exec 3<>/dev/tcp/{host}/{port}' 2>/dev/null"
            " || python3 -c 'import socket; socket.create_connection((\"{host}\", {port}), 10)' 2>/dev/null"
            " || nc -z -w 10 {host} {port} )").format(host=host, port=port)


def _build_dockerfile(base_image: str, host: str, port: int, endpoint: str) -> str:
    return ("FROM {base}\n"
            "ARG PROBE_ENDPOINT={endpoint}\n"
            "RUN {chain} && echo PREFLIGHT_TCP_OK ${{PROBE_ENDPOINT}}\n").format(
        base=base_image, endpoint=endpoint, chain=_probe_chain(host, port))


def collect(evidence_dir: Path, task_id: str, environment: str, endpoint: str,
            image: str = "ubuntu:22.04", base_image: str = "ubuntu:22.04", reference: str = "",
            network: str = "bridge", builder: str = "") -> dict:
    """执行探测并落盘证据；返回证据记录。探测失败时抛出 SystemExit(1)。"""
    if environment not in {"test", "build", "image_pull"}:
        raise SystemExit("environment 只支持 test / build / image_pull")
    if environment == "image_pull":
        if not reference:
            raise SystemExit("image_pull 环境必须提供 --reference")
        host, port, endpoint = batch_migrate._network_endpoint_parts(
            batch_migrate._preflight_registry_endpoint(
                batch_migrate._preflight_endpoint_for_dependency({"dependency": "source_image", "reference": reference}, reference)))
        command = ["docker", "pull", reference]
        operation = "docker pull"
        builder_name = None
        network_mode = None
    else:
        host, port, endpoint = batch_migrate._network_endpoint_parts(endpoint)
        if network not in {"bridge", "host"}:
            raise SystemExit("network 只支持 bridge / host（host 须已获用户授权）")
        if environment == "test":
            command = ["docker", "run", "--rm", "--network", network, "--pull=never", image, "sh", "-c",
                       _probe_chain(host, port) + " && echo PREFLIGHT_TCP_OK " + endpoint]
            operation = "docker run"
            builder_name = None
            network_mode = network
        else:
            context = Path(tempfile.mkdtemp(prefix="probe-build-"))
            try:
                (context / "Dockerfile").write_text(_build_dockerfile(base_image, host, port, endpoint), encoding="utf-8")
                command = ["docker", "buildx", "build", "--no-cache", "--network", "default" if network == "bridge" else network,
                           "--build-arg", "PROBE_ENDPOINT=" + endpoint]
                if builder:
                    command += ["--builder", builder]
                    builder_name = builder
                else:
                    builder_name = None
                command.append(str(context))
                operation = "docker buildx build"
                network_mode = network
                record = _run_and_record(evidence_dir, task_id, environment, endpoint, command, operation, builder_name, network_mode, _marker_ok, endpoint)
                return record
            finally:
                shutil.rmtree(str(context), ignore_errors=True)
    return _run_and_record(evidence_dir, task_id, environment, endpoint, command, operation, builder_name, network_mode,
                           _pull_status_ok if environment == "image_pull" else _marker_ok,
                           reference if environment == "image_pull" else endpoint)


def _run_and_record(evidence_dir: Path, task_id: str, environment: str, endpoint: str, command: list,
                    operation: str, builder_name, network_mode, success_check, check_arg: str) -> dict:
    evidence_dir.mkdir(parents=True, exist_ok=True)
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", "{}-{}-{}".format(environment, task_id, endpoint))
    output_path = (evidence_dir / (safe + ".output.log")).resolve()
    evidence_path = (evidence_dir / (safe + ".evidence.json")).resolve()
    try:
        result = subprocess.run(command, text=True, capture_output=True, timeout=3600)
        output = (result.stdout or "") + (result.stderr or "")
        returncode = result.returncode
    except (OSError, subprocess.TimeoutExpired) as exc:
        output, returncode = str(exc), 1
    output_path.write_text(output, encoding="utf-8")
    if returncode != 0 or not success_check(output, check_arg):
        sys.stderr.write("探测失败（returncode={}）。原始输出已保存: {}\n{}\n".format(returncode, output_path, output[-2000:]))
        raise SystemExit(1)
    record = {"task_id": task_id, "environment": environment, "endpoint": endpoint, "operation": operation,
              "command": command, "returncode": 0, "observed_at": time.time(), "output_path": str(output_path)}
    if builder_name is not None:
        record["builder"] = builder_name
    if network_mode is not None:
        record["network_mode"] = network_mode
    evidence_path.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print("证据已生成: " + str(evidence_path))
    print("请在 config/batch-migration.yaml 的 preflight.probe_evidence 追加：")
    print("  - task_id: \"{}\"\n    environment: \"{}\"\n    endpoint: \"{}\"\n    ok: true\n    evidence_path: \"{}\"".format(
        task_id, environment, endpoint, evidence_path))
    return record


def main() -> int:
    parser = argparse.ArgumentParser(description="采集批量预检的网络探测证据（test/build/image_pull 环境）")
    parser.add_argument("--evidence-dir", required=True, help="证据输出目录（建议 <run-dir>/preflight-evidence）")
    parser.add_argument("--task-id", required=True, help="任务 ID 或 shared")
    parser.add_argument("--environment", required=True, choices=["test", "build", "image_pull"])
    parser.add_argument("--endpoint", default="", help="host:port 或 URL（image_pull 环境可省略，自动从镜像引用推导）")
    parser.add_argument("--image", default="ubuntu:22.04", help="test 环境使用的本地测试镜像")
    parser.add_argument("--base-image", default="ubuntu:22.04", help="build 环境的本地 FROM 基础镜像")
    parser.add_argument("--reference", default="", help="image_pull 环境要拉取的镜像引用")
    parser.add_argument("--network", default="bridge", choices=["bridge", "host"], help="test/build 网络模式（host 须已授权）")
    parser.add_argument("--builder", default="", help="build 环境的 Buildx builder 名（默认使用当前默认 builder）")
    args = parser.parse_args()
    if args.environment != "image_pull" and not args.endpoint:
        parser.error("test/build 环境必须提供 --endpoint")
    collect(Path(args.evidence_dir), args.task_id, args.environment, args.endpoint,
            image=args.image, base_image=args.base_image, reference=args.reference,
            network=args.network, builder=args.builder)
    return 0


if __name__ == "__main__":
    sys.exit(main())
