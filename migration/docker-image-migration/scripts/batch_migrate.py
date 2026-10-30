#!/usr/bin/env python3
"""Docker 镜像批量迁移控制器。

控制器只调度任务；单镜像迁移规则始终由 docker-image-migration Skill 执行。
每个尝试都会新建一个 Agent 执行单元，旧进程不复用。
"""
from __future__ import annotations

import argparse
import dataclasses
import enum
import fcntl
import hashlib
import json
import math
import os
import random
import re
import shutil
import signal
import socket
import string
import subprocess
import sys
import tempfile
import time
from datetime import timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Optional

from agent_adapter import (  # noqa: E402 — 适配器扩展接口，第三方可实现
    AgentAdapter,
    ConfigurationError as AdapterConfigurationError,
    ExecutionHandle,
    build_adapter,
    redact,
    redact_text,
    validate_adapter_config,
    validate_command,
)

# ─── 全局常量 ────────────────────────────────────────────────────
DEFAULT_BUILDKIT_IMAGE = "moby/buildkit:buildx-stable-1"  # BuildKit 默认运行镜像
MAX_INPUT_FILE_BYTES = 1024 * 1024  # 输入文件大小上限 1 MiB
# 无硬性任务数上限；资源预算与 WORKER_COUNT 共同限制实际并发，任务数仅受磁盘和运行时间约束
MAX_TEXT_FIELD_LENGTH = 4096  # 单行文本字段最大长度
DEFAULT_TASK_CPU = 4  # 单任务默认 CPU 核数预算
DEFAULT_TASK_MEMORY_MB = 8192  # 单任务默认内存限额 (MiB)
DEFAULT_TASK_DISK_MB = 20480  # 单任务默认磁盘预算 (MiB)
DEFAULT_TASK_PIDS = 512  # 单任务默认 PID 上限
BACKEND_PROBE_BASE_SEC = 10  # 后端探活（BuildKit / 任务容器状态）初始间隔
BACKEND_PROBE_MAX_SEC = 60  # 后端探活指数退避上限
PROMPT_TEMPLATE_PATH = Path(__file__).resolve().parents[1] / "templates" / "single-image-agent-prompt.template.txt"  # 单任务 Prompt 模板
INTAKE_TEMPLATE_PATH = Path(__file__).resolve().parents[1] / "templates" / "batch-task-intake.template.txt"  # 批量任务导入 Prompt 模板
BATCH_CONFIG_TEMPLATE_PATH = Path(__file__).resolve().parents[1] / "templates" / "batch-migration-config.example.yaml"  # 带注释的批量配置模板
VALID_COMMAND_PLACEHOLDERS = {"{prompt_path}", "{task_dir}", "{task_id}"}  # 命令模板允许的占位符白名单
RETRYABLE_PATTERNS = ("429", "408", "500", "502", "503", "504", "connection reset", "connection timed out", "timeout")  # 可重试的 Registry/网络错误特征
RETRY_AFTER_PATTERN = re.compile(r"(?im)(?:^|[\{,\s\"]+)retry-after\"?\s*[:=]\s*\"?([^\s,;}\"]+)")  # 从 HTTP 响应头/JSON 提取 Retry-After 值
DOCKERFILE_FROM_PATTERN = re.compile(r"(?im)^\s*FROM\s+(?:--platform=[^\s]+\s+)?([^\s]+)")  # 匹配 Dockerfile FROM 指令中的基础镜像
DOCKERFILE_NETWORK_PATTERN = re.compile(r"(?im)^\s*RUN\s+.*\b(?:apt(?:-get)?\s+(?:update|install)|apk\s+add|yum\s+(?:install|update)|dnf\s+(?:install|update)|pip(?:3)?\s+install|npm\s+(?:install|ci)|yarn\s+(?:install|add)|pnpm\s+(?:install|add)|go\s+mod\s+download|mvn\s+|gradle\s+)")  # 匹配 Dockerfile 中可能联网下载依赖的 RUN 指令
_SESSION_ID_PATTERN = re.compile(r'"sessionID"\s*:\s*"([^"]+)"')  # 从 Agent JSONL 日志提取 session ID
_TASK_ID_SANITIZER = re.compile(r"[^a-z0-9]")  # builder 名称中 task_id 的合法字符过滤
_SWAP_FREE_PATTERN = re.compile(r"free = ([0-9.]+)M")  # macOS sysctl vm.swapusage 解析
_ANSI_ESCAPE_PATTERN = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")  # ANSI 控制序列剥离，防御日志注入
# ─── 任务目录内的标准文件名 ────────────────────────────────────────
TASK_EXECUTION_STATUS_FILE = "task-execution-status.json"  # Agent 持续写入的运行阶段和端口状态
AGENT_EXECUTION_HANDLE_FILE = "agent-execution-handle.json"  # 执行句柄元数据（PID、cgroup、脱敏命令等）
BUILDKIT_BUILDER_SETUP_FILE = "buildkit-builder-setup.json"  # 本任务 BuildKit builder 创建与验收证据
MANUAL_INTERVENTION_HANDOFF_FILE = "manual-intervention-guide.json"  # 人工交接指南（仅失败/阻塞时生成）
EXTERNAL_SERVICE_RETRY_EVIDENCE_FILE = "external-service-retry-evidence.json"  # Agent 记录的 HTTP/Registry 响应和 Retry-After 证据
TASK_DEFINITION_FILE = "task-definition.json"  # 不可变任务输入与控制器补充的元数据
AGENT_TASK_PROMPT_FILE = "agent-task-prompt.txt"  # 已渲染的单任务 Prompt
TASK_FINAL_RESULT_FILE = "task-final-result.json"  # 控制器写入的最终状态、失败原因和人工交接信息
TASK_REPORT_DIR = "build_reports"  # Worker 单项目报告目录
TASK_REPORT_FILE_TEMPLATE = "{}.json"  # 批量任务以 task_id 作为安全的 project 名
TASK_EXECUTION_PLAN_FILE = "task-execution-plan.json"  # 控制器编译的 Worker 可直接执行的计划
DIAGNOSIS_PATTERNS = (  # （分类名, 日志特征元组, 解释）—— diagnose_execution 逐项匹配
    ("AUTHORIZATION_REQUIRED", ("permission denied", "access denied", "authorization required", "interactive login", "login required", "sudo password"), "Agent 可能正在等待人工授权或交互登录；控制器不能替代用户完成授权。"),
    ("REGISTRY_AUTHENTICATION", ("401", "403", "unauthorized", "denied: requested access"), "Registry 或依赖源认证失败；需要检查受控凭据引用或访问权限。"),
    ("NETWORK_UNREACHABLE", ("temporary failure in name resolution", "no such host", "network is unreachable", "connection timed out", "connection reset", "tls handshake timeout"), "网络、DNS、代理或外部服务可能不可用；需要结合预检和网络日志确认。"),
    ("RESOURCE_PRESSURE", ("out of memory", "cannot allocate memory", "no space left on device", "resource temporarily unavailable", "pids.max"), "任务可能触及内存、磁盘、PID 或其他资源约束。"),
    ("BUILD_IN_PROGRESS_OR_SLOW", ("exporting layers", "building", "load build definition", "pulling fs layer", "running in "), "日志显示构建或拉取活动；镜像/依赖较大或构建较慢，不能仅凭控制器确定为故障。"),
)


ConfigurationError = AdapterConfigurationError


def validate_text(value: Any, field: str, *, limit: int = MAX_TEXT_FIELD_LENGTH) -> str:
    """校验文本字段：非空、单行、不超过长度限制、不含空字符。"""
    if not isinstance(value, str) or not value or len(value) > limit or any(character in value for character in ("\x00", "\r", "\n")):
        raise ConfigurationError("{} 必须是长度不超过 {} 的非空单行字符串".format(field, limit))
    return value


def validate_port(value: str, field: str, *, protocol_optional: bool) -> None:
    """校验端口字符串格式，支持可选协议后缀（如 8080/tcp）。"""
    pattern = r"([0-9]{1,5})(?:/(tcp|udp))?" if protocol_optional else r"([0-9]{1,5})/(tcp|udp)"
    match = re.fullmatch(pattern, value)
    if not match or not 1 <= int(match.group(1)) <= 65535:
        raise ConfigurationError("{} 包含非法端口: {!r}".format(field, value))


class TaskState(str, enum.Enum):
    """任务状态枚举。终态任务不再被调度。"""
    PENDING = "PENDING"
    RETRY_WAIT = "RETRY_WAIT"
    RUNNING = "RUNNING"
    SUCCESS = "SUCCESS"
    FAILED = "FAILED"
    BLOCKED = "BLOCKED"
    TIMEOUT = "TIMEOUT"
    CANCELLED = "CANCELLED"
    SKIPPED = "SKIPPED"  # 用户在确认时明确跳过该任务，或任务被 intervention_policy 标记为跳过

    @property
    def terminal(self) -> bool:
        """判断该状态是否为终态（不会再被调度）。"""
        return self in {self.SUCCESS, self.FAILED, self.BLOCKED, self.TIMEOUT, self.CANCELLED, self.SKIPPED}


@dataclasses.dataclass
class SingleImageTask:
    """单镜像迁移任务数据模型。每个任务对应一个源镜像到一个目标 ARM64 镜像的完整迁移单元。"""
    task_id: str
    source_image: str
    target_image: str
    migration_mode: str
    dockerfile_path: Optional[str] = None
    build_context: Optional[str] = None
    collected_data_path: Optional[str] = None
    test_requirement: Optional[str] = None
    host_ports: list[str] = dataclasses.field(default_factory=list)
    source: Optional[str] = None
    allowed_candidates: list[Any] = dataclasses.field(default_factory=list)
    state: TaskState = TaskState.PENDING
    attempts: int = 0
    failure_reason: Optional[str] = None
    intervention: Optional[dict[str, Any]] = None
    retry_at: float = 0.0
    validation_ports: list[str] = dataclasses.field(default_factory=list)
    build_context_workspace: Optional[str] = None
    builder_name: Optional[str] = None

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "SingleImageTask":
        required = ("task_id", "source_image", "target_image", "migration_mode")
        absent = [name for name in required if not raw.get(name)]
        if absent:
            raise ConfigurationError("任务缺少必填字段: " + ", ".join(absent))
        task_id = validate_text(raw["task_id"], "task_id", limit=128)
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", task_id):
            raise ConfigurationError("非法 task_id: {!r}".format(task_id))
        for field in ("source_image", "target_image", "migration_mode"):
            validate_text(raw[field], field)
        ports = raw.get("host_ports", [])
        if not isinstance(ports, list) or len(ports) > 64 or not all(isinstance(port, str) for port in ports):
            raise ConfigurationError("host_ports 必须是最多 64 项的端口字符串数组")
        for port in ports:
            validate_port(port, "host_ports", protocol_optional=True)
        validation_ports = raw.get("validation_ports", [])
        if not isinstance(validation_ports, list) or len(validation_ports) > 64 or not all(isinstance(port, str) for port in validation_ports):
            raise ConfigurationError("validation_ports 必须是最多 64 项的端口/协议字符串数组")
        # 这是控制器为未声明固定端口的任务持久化的动态映射策略标识，不是端口值。
        if validation_ports == ["docker_dynamic_at_container_start"]:
            validation_ports = []
        for port in validation_ports:
            validate_port(port, "validation_ports", protocol_optional=False)
        values = {field.name: raw[field.name] for field in dataclasses.fields(cls) if field.name in raw}
        values["validation_ports"] = validation_ports
        if "state" in values:
            values["state"] = TaskState(values["state"])
        return cls(**values)

    def to_dict(self) -> dict[str, Any]:
        result = dataclasses.asdict(self)
        result["state"] = self.state.value
        if result.get("source") is None:
            result.pop("source", None)
        if not result.get("allowed_candidates"):
            result.pop("allowed_candidates", None)
        return result


def terminate_process_group(handle: ExecutionHandle, grace_sec: int = 30) -> dict[str, Any]:
    """终止本地进程组，并返回实际处置证据；不会猜测业务根因。"""
    result = {"requested": True, "grace_sec": grace_sec, "term_sent": False, "kill_sent": False, "already_exited": False}
    if handle.process and handle.process.poll() is not None:
        result["already_exited"] = True
        return result
    try:
        process_group = handle.process_group_id or handle.pid
        if process_group:
            os.killpg(process_group, signal.SIGTERM)
            result["term_sent"] = True
            deadline = time.monotonic() + max(0, grace_sec)
            while handle.process and handle.process.poll() is None and time.monotonic() < deadline:
                time.sleep(0.2)
            if handle.process and handle.process.poll() is None:
                os.killpg(process_group, signal.SIGKILL)
                result["kill_sent"] = True
    except (ProcessLookupError, PermissionError) as exc:
        result["termination_error"] = str(exc)
    return result


def require_regular_file(path: Path, description: str, *, max_bytes: int = MAX_INPUT_FILE_BYTES) -> None:
    """断言路径是普通文件（非符号链接）且不超过大小限制。"""
    try:
        metadata = path.lstat()
    except OSError as exc:
        raise ConfigurationError("无法读取{}: {}".format(description, redact_text(str(exc)))) from exc
    if path.is_symlink() or not path.is_file():
        raise ConfigurationError("{}必须是普通文件，禁止符号链接: {}".format(description, redact_text(str(path))))
    if metadata.st_size > max_bytes:
        raise ConfigurationError("{}超过 {} 字节限制".format(description, max_bytes))


def load_data(path: Path) -> Any:
    """读取 JSON 或 YAML 输入文件，校验为普通文件、UTF-8、非符号链接。"""
    require_regular_file(path, "输入文件")
    try:
        content = path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise ConfigurationError("输入文件必须是 UTF-8 文本") from exc
    if path.suffix.lower() == ".json":
        return json.loads(content)
    try:
        import yaml  # type: ignore  # noqa: F401
    except ImportError as exc:
        raise ConfigurationError("YAML 配置需要 PyYAML：pip install pyyaml") from exc
    return yaml.safe_load(content) or {}


def generate_default_config(run_dir: Path) -> Path:
    """按本机资源渲染带注释的配置模板，写到 <run-dir>/config/batch-migration.yaml。
    业务 Agent 可在此基础上让用户微调后确认；不覆盖已有配置。"""
    config_dir = run_dir / "config"
    config_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    config_path = config_dir / "batch-migration.yaml"
    if config_path.is_file():
        return config_path  # 不覆盖用户已有配置
    try:
        import yaml  # type: ignore  # noqa: F401
    except ImportError as exc:
        raise ConfigurationError("YAML 配置需要 PyYAML：pip install pyyaml") from exc
    if not BATCH_CONFIG_TEMPLATE_PATH.is_file():
        raise ConfigurationError("批量配置模板不存在: " + str(BATCH_CONFIG_TEMPLATE_PATH))
    resources = detect_resources(run_dir)
    cpu = resources["cpu"]
    mem_mb = resources["memory_total_mb"]
    # 根据机器规格推荐参数
    task_mem = min(8192, max(2048, mem_mb // 4))
    values = {
        "WORKER_COUNT": str(max(1, min(3, cpu // 4))),
        "TASK_MEMORY_LIMIT_MB": str(task_mem),
        "TASK_MEMORY_SWAP_MB": str(task_mem),
        "PAUSE_MEMORY_AVAILABLE_MB": str(max(4096, mem_mb // 4)),
        "HARD_MEMORY_AVAILABLE_MB": str(max(2048, mem_mb // 8)),
    }
    try:
        rendered = string.Template(BATCH_CONFIG_TEMPLATE_PATH.read_text(encoding="utf-8")).substitute(values)
    except (KeyError, ValueError) as exc:
        raise ConfigurationError("批量配置模板格式非法: {}".format(exc)) from exc
    config_path.write_text(rendered, encoding="utf-8")
    os.chmod(config_path, 0o600)
    return config_path


def render_intake_prompt(run_dir: Path) -> Path:
    """渲染批量任务导入 Prompt 模板，输出到 <run-dir>/input/task-intake.prompt.txt。"""
    if not INTAKE_TEMPLATE_PATH.is_file():
        raise ConfigurationError("批量任务导入 Prompt 模板不存在: " + str(INTAKE_TEMPLATE_PATH))
    intake_dir = run_dir / "input"
    intake_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    values = {"skill_path": str(Path(__file__).resolve().parents[1] / "SKILL.md"), "run_dir": str(run_dir), "candidate_tasks_path": str(intake_dir / "candidate-tasks.json"), "confirmation_path": str(intake_dir / "batch-confirmation.json")}
    try:
        rendered = string.Template(INTAKE_TEMPLATE_PATH.read_text(encoding="utf-8")).substitute(values)
    except (KeyError, ValueError) as exc:
        raise ConfigurationError("批量任务导入 Prompt 模板格式非法: {}".format(exc)) from exc
    output = intake_dir / "task-intake.prompt.txt"
    output.write_text(rendered, encoding="utf-8")
    os.chmod(output, 0o600)
    return output


def dependency_plan_fingerprint(plan: Any) -> str:
    """为业务 Agent 的依赖决策生成稳定 SHA-256 指纹，确保预检和执行使用同一计划。"""
    try:
        canonical = json.dumps(plan, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    except (TypeError, ValueError) as exc:
        raise ConfigurationError("dependency_acquisition_plan 无法序列化") from exc
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def derive_default_dependency_plan(
    tasks: list[SingleImageTask],
    existing_plan: Optional[Any] = None,
    *,
    default_source: str = "remote",
    buildkit_image: str = DEFAULT_BUILDKIT_IMAGE,
) -> list[dict[str, Any]]:
    """根据候选任务列表与 Dockerfile 自动推导或补全 dependency_acquisition_plan。"""
    if default_source not in {"local", "remote"}:
        raise ConfigurationError("default_source 必须是 local 或 remote")
    entries: list[dict[str, Any]] = [dict(item) for item in dependency_entries(existing_plan)] if existing_plan is not None else []
    if not any(item.get("dependency") == "buildkit_runtime" and item.get("task_id", "shared") == "shared" for item in entries):
        entries.append({"dependency": "buildkit_runtime", "task_id": "shared", "source": default_source, "reference": buildkit_image})
    for task in tasks:
        task_source = task.source if task.source in {"local", "remote"} else default_source
        if not any(item.get("dependency") == "source_image" and item.get("task_id") == task.task_id for item in entries):
            source_entry: dict[str, Any] = {"dependency": "source_image", "task_id": task.task_id, "source": task_source, "reference": task.source_image}
            if task.allowed_candidates:
                source_entry["allowed_candidates"] = list(task.allowed_candidates)
            entries.append(source_entry)
        dockerfile_candidates = [Path(p).expanduser() for p in (task.dockerfile_path, str(Path(task.build_context).expanduser() / "Dockerfile") if task.build_context else None) if p]
        dockerfile = next((cand for cand in dockerfile_candidates if cand.is_file() and not cand.is_symlink()), None)
        if dockerfile is not None:
            content = dockerfile.read_text(encoding="utf-8", errors="replace") if dockerfile.is_file() else ""
            base_images = [m.group(1) for m in DOCKERFILE_FROM_PATTERN.finditer(content) if m.group(1).lower() != "scratch" and not m.group(1).startswith("$")]
            existing_bases = {cand["reference"] for item in entries if item.get("dependency") == "base_image" and item.get("task_id") in {task.task_id, "shared"} for cand in dependency_candidates(item)}
            for base_img in dict.fromkeys(base_images):
                if base_img not in existing_bases and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/:@-]{0,511}", base_img):
                    entries.append({"dependency": "base_image", "task_id": task.task_id, "source": task_source, "reference": base_img})
                    existing_bases.add(base_img)
    return entries


def build_expected_dependency_plan(tasks: list[SingleImageTask], *, default_source: str = "remote") -> dict[str, Any]:
    """直接从候选任务构建依赖获取计划与指纹。"""
    plan = derive_default_dependency_plan(tasks, default_source=default_source)
    return {
        "dependency_acquisition_plan": plan,
        "dependency_plan_fingerprint": dependency_plan_fingerprint(plan),
    }


def load_confirmation(path: Path, expected_plan: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    try:
        confirmation = load_data(path)
    except (OSError, json.JSONDecodeError, ConfigurationError) as exc:
        raise ConfigurationError("无法读取业务 Agent 生成的确认记录: {}".format(redact_text(str(exc)))) from exc
    if not isinstance(confirmation, dict) or confirmation.get("confirmed") is not True or confirmation.get("batch_enabled") is not True:
        raise ConfigurationError("批量任务尚未获得用户明确确认；请先由业务 Agent 完成任务导入和确认")
    if expected_plan is not None:
        confirmation.setdefault("dependency_acquisition_plan", expected_plan["dependency_acquisition_plan"])
        confirmation.setdefault("dependency_plan_fingerprint", expected_plan["dependency_plan_fingerprint"])
    required = ("confirmed_at", "task_source", "dependency_acquisition_plan", "BUILD_TIMEOUT_MIN", "WORKER_STALL_TIMEOUT_MIN", "MAX_RETRY", "WORKER_COUNT", "intervention_policy")
    absent = [key for key in required if key not in confirmation]
    if absent:
        raise ConfigurationError("确认记录缺少字段: " + ", ".join(absent))
    dependency_plan = confirmation.get("dependency_acquisition_plan")
    if not isinstance(dependency_plan, (list, dict)):
        raise ConfigurationError("dependency_acquisition_plan 必须为数组或对象，描述已确认的本地/远程依赖获取方式")
    fingerprint = dependency_plan_fingerprint(dependency_plan)
    if expected_plan is not None:
        if fingerprint != expected_plan["dependency_plan_fingerprint"]:
            raise ConfigurationError("确认记录的依赖计划与预检计划不一致；变更依赖决策后必须重新执行 --preflight-only")
        if confirmation.get("dependency_plan_fingerprint") != fingerprint:
            raise ConfigurationError("确认记录必须写入与预检计划一致的 dependency_plan_fingerprint")
    retry_task_ids = confirmation.get("resume_retry_task_ids", [])
    if not isinstance(retry_task_ids, list) or not all(isinstance(task_id, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", task_id) for task_id in retry_task_ids):
        raise ConfigurationError("resume_retry_task_ids 必须是合法 task_id 字符串数组")
    return confirmation


def atomic_json(path: Path, payload: Any) -> None:
    """原子写入 JSON 文件：先写临时文件再 os.replace，避免并发读写看到不完整内容。"""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.exists() and path.is_symlink():
        raise ConfigurationError("拒绝覆盖符号链接文件: " + redact_text(str(path)))
    try:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, prefix=".tmp-", delete=False) as stream:
            temporary = Path(stream.name)
            os.chmod(temporary, 0o600)
            json.dump(payload, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
        os.replace(temporary, path)
    finally:
        if "temporary" in locals() and temporary.exists():
            temporary.unlink()


def append_jsonl(path: Path, payload: dict[str, Any]) -> None:
    """追加一行 JSONL 日志，用于控制器日志和资源指标流。"""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.exists() and path.is_symlink():
        raise ConfigurationError("拒绝写入符号链接日志: " + redact_text(str(path)))
    with path.open("a", encoding="utf-8") as stream:
        os.chmod(path, 0o600)
        stream.write(json.dumps(payload, ensure_ascii=False) + "\n")


def command_output(command: list[str], timeout: int = 10) -> tuple[int, str]:
    """执行外部命令并返回 (exit_code, combined_output)；超时或 OSError 返回 (1, error_str)。"""
    try:
        result = subprocess.run(command, text=True, capture_output=True, timeout=timeout)
        return result.returncode, (result.stdout + result.stderr).strip()
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 1, str(exc)


def detect_resources(work_dir: Path) -> dict[str, Any]:
    """探测宿主机资源：CPU 核数、内存/可用/Swap、磁盘可用/inode、1 分钟负载。\n    Linux 读取 /proc/meminfo；macOS 回退到 sysctl + vm_stat。"""
    cpu = os.cpu_count() or 1
    memory_total = memory_available = swap_free = 0
    try:
        values = {line.split(":", 1)[0]: line.split(":", 1)[1].strip() for line in Path("/proc/meminfo").read_text().splitlines() if ":" in line}
        memory_total = int(values["MemTotal"].split()[0]) // 1024
        memory_available = int(values.get("MemAvailable", values["MemFree"]).split()[0]) // 1024
        swap_free = int(values.get("SwapFree", "0 kB").split()[0]) // 1024
    except (OSError, KeyError, ValueError):
        # macOS / BSD 回退：通过 sysctl 获取物理内存，通过 vm_stat 估算可用内存
        try:
            total_bytes = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
            memory_total = total_bytes // 1024 // 1024
        except (AttributeError, OSError, ValueError):
            pass
        # 尝试通过 sysctl 获取可用内存（macOS: hw.memsize 已含在 total 中；可用需 vm_stat）
        if memory_available == 0 and memory_total > 0:
            code, output = command_output(["sysctl", "-n", "vm.page_free_count", "vm.page_inactive_count", "vm.page_size"], timeout=5)
            if code == 0:
                try:
                    parts = output.split()
                    if len(parts) >= 3:
                        page_free = int(parts[0])
                        page_inactive = int(parts[1])
                        page_size = int(parts[2])
                        memory_available = (page_free + page_inactive) * page_size // 1024 // 1024
                except (ValueError, IndexError):
                    pass
            # 仍无法获取可用内存时，保守估计为总量的 50%
            if memory_available == 0:
                memory_available = memory_total // 2
        code, output = command_output(["sysctl", "-n", "vm.swapusage"])
        match = _SWAP_FREE_PATTERN.search(output) if code == 0 else None
        if match:
            swap_free = int(float(match.group(1)))
    usage = shutil.disk_usage(work_dir)
    inode_free = None
    try:
        stats = os.statvfs(work_dir)
        inode_free = stats.f_favail
    except OSError:
        pass
    return {"cpu": cpu, "memory_total_mb": memory_total, "memory_available_mb": memory_available, "swap_free_mb": swap_free, "disk_free_mb": usage.free // 1024 // 1024, "inode_free": inode_free, "load_1m": os.getloadavg()[0] if hasattr(os, "getloadavg") else None}


def docker_runtime_metrics() -> dict[str, Any]:
    """采样 Docker 运行时指标：容器数、BuildKit 缓存占用。"""
    code, output = command_output(["docker", "system", "df", "--format", "{{json .}}"])
    cache = redact_text(output[:4000]) if code == 0 else "unavailable: " + redact_text(output[:500])
    code, output = command_output(["docker", "ps", "-q"])
    return {"running_containers": len([line for line in output.splitlines() if line]) if code == 0 else None, "buildkit_cache": cache}


CGROUP_MOUNT_FALLBACK = Path("/sys/fs/cgroup")
CGROUP_DIR_PREFIX = "image-migration-"
CGROUP_REQUIRED_CONTROLLERS = ("cpu", "memory", "pids")


def cgroup_v2_mount() -> Optional[Path]:
    """从 /proc/self/mountinfo 找出 cgroup2 挂载点；无法确认时回退 /sys/fs/cgroup。"""
    try:
        for line in Path("/proc/self/mountinfo").read_text(encoding="utf-8").splitlines():
            left, separator, right = line.partition(" - ")
            if not separator or not right.startswith("cgroup2 "):
                continue
            fields = left.split()
            if len(fields) >= 5:
                return Path(fields[4].replace("\\040", " "))
    except OSError:
        pass
    if (CGROUP_MOUNT_FALLBACK / "cgroup.controllers").is_file():
        return CGROUP_MOUNT_FALLBACK
    return None


def cgroup_capabilities(scheduler: dict[str, Any]) -> dict[str, Any]:
    """检测 cgroup v2 控制器、父组下放情况和写权限，不修改系统。

    CGROUP_BASE 默认取 cgroup2 挂载点；非 root 部署可指向 systemd/上层平台
    已委派的可写子树。
    """
    mount = cgroup_v2_mount()
    capabilities: dict[str, Any] = {
        "version": "none",
        "mount": None,
        "base": None,
        "controllers": [],
        "subtree_control": [],
        "missing_controllers": list(CGROUP_REQUIRED_CONTROLLERS),
        "disabled_controllers": list(CGROUP_REQUIRED_CONTROLLERS),
        "writable": False,
        "swap_limit_supported": False,
        "applied_possible": False,
        "reason": "cgroup v2 未启用或 /sys/fs/cgroup 不可用",
    }
    if mount is None:
        return capabilities
    capabilities.update({"version": "v2", "mount": str(mount)})
    base = Path(str(scheduler.get("CGROUP_BASE") or mount)).expanduser()
    if not base.is_absolute():
        capabilities["reason"] = "CGROUP_BASE 必须是绝对路径"
        return capabilities
    try:
        base = base.resolve()
        mount = mount.resolve()
        base.relative_to(mount)
    except (OSError, ValueError):
        capabilities["reason"] = "CGROUP_BASE 必须位于 cgroup2 挂载点 {} 之内".format(mount)
        return capabilities
    capabilities["base"] = str(base)
    controllers_file = base / "cgroup.controllers"
    if not base.is_dir() or not controllers_file.is_file():
        capabilities["reason"] = "CGROUP_BASE 不存在或不是 cgroup v2 目录: {}".format(base)
        return capabilities
    try:
        controllers = controllers_file.read_text(encoding="utf-8").split()
        subtree_control = (base / "cgroup.subtree_control").read_text(encoding="utf-8").split()
    except OSError as exc:
        capabilities["reason"] = "无法读取 cgroup 接口文件: {}".format(exc)
        return capabilities
    # 读取 cgroup.subtree_control 时内核返回空格分隔的控制器名；兼容带 "+" 的写法
    enabled = {item.lstrip("+") for item in subtree_control if item.strip()}
    missing = [name for name in CGROUP_REQUIRED_CONTROLLERS if name not in controllers]
    disabled = [name for name in CGROUP_REQUIRED_CONTROLLERS if name not in enabled]
    capabilities.update({
        "controllers": controllers,
        "subtree_control": subtree_control,
        "missing_controllers": missing,
        "disabled_controllers": disabled,
        "writable": os.access(base, os.W_OK),
        "swap_limit_supported": (base / "memory.swap.max").is_file(),
    })
    if missing:
        capabilities["reason"] = "cgroup 缺少控制器: " + ", ".join(missing)
    elif disabled:
        capabilities["reason"] = "父组未下放控制器（cgroup.subtree_control）: " + ", ".join(disabled)
    elif not capabilities["writable"]:
        capabilities["reason"] = "当前用户对 {} 无写权限；需 root，或由 systemd/上层平台委派可写子树".format(base)
    else:
        capabilities["applied_possible"] = True
        capabilities["reason"] = ""
    return capabilities


def cgroup_apply(pid: int, task_dir: Path, scheduler: dict[str, Any]) -> dict[str, Any]:
    """将 Agent CLI 进程纳入任务 cgroup v2，设置 CPU/内存/Swap/PID 限制。

    无法实施硬限制时返回降级证据（含缺失控制器/未下放/权限原因），不得声称已限流。
    """
    capabilities = cgroup_capabilities(scheduler)
    if not capabilities["applied_possible"]:
        return {"applied": False, "reason": capabilities["reason"], "base": capabilities["base"], "capabilities": capabilities}
    base = Path(capabilities["base"])
    group = base / "{}{}".format(CGROUP_DIR_PREFIX, task_dir.name)
    limits = {
        # CPU 格式为 "quota period"，如 "400000 100000" = 4 核
        "cpu.max": "{} 100000".format(int(scheduler.get("TASK_CPU_LIMIT", DEFAULT_TASK_CPU)) * 100000),
        "memory.max": str(int(scheduler.get("TASK_MEMORY_LIMIT_MB", DEFAULT_TASK_MEMORY_MB)) * 1024 * 1024),
        "pids.max": str(int(scheduler.get("TASK_PIDS_LIMIT", DEFAULT_TASK_PIDS))),
    }
    try:
        group.mkdir(exist_ok=True)
        for name, value in limits.items():
            (group / name).write_text(value, encoding="utf-8")
    except OSError as exc:
        try:
            os.rmdir(str(group))
        except OSError:
            pass
        return {"applied": False, "reason": "写入 cgroup 限制失败: {}".format(exc), "base": str(base), "path": str(group), "capabilities": capabilities}
    warnings = []
    if capabilities["swap_limit_supported"]:
        try:
            (group / "memory.swap.max").write_text(str(int(scheduler.get("TASK_MEMORY_SWAP_MB", DEFAULT_TASK_MEMORY_MB)) * 1024 * 1024), encoding="utf-8")
        except OSError as exc:
            # Swap 限制是可选能力；失败时保留其余硬限制并留下证据
            warnings.append("memory.swap.max 未生效: {}".format(exc))
    else:
        warnings.append("内核未提供 memory.swap.max，Swap 限制未生效")
    try:
        (group / "cgroup.procs").write_text(str(pid), encoding="utf-8")
    except OSError as exc:
        try:
            os.rmdir(str(group))
        except OSError:
            pass
        return {"applied": False, "reason": "无法将进程移入 cgroup: {}".format(exc), "base": str(base), "path": str(group), "capabilities": capabilities}
    result = {"applied": True, "path": str(group), "base": str(base), "warnings": warnings}
    return result


def _evacuate_cgroup_procs(group: Path, targets: list[Optional[str]]) -> list[str]:
    """将任务 cgroup 内残留进程尽量迁出；返回未能迁移的 PID 列表。"""
    procs_path = group / "cgroup.procs"
    try:
        pids = [line.strip() for line in procs_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    except OSError:
        return []
    remaining = []
    for pid_str in pids:
        moved = False
        for target in targets:
            if not target:
                continue
            try:
                (Path(target) / "cgroup.procs").write_text(pid_str, encoding="utf-8")
                moved = True
                break
            except OSError:
                continue  # 目标组可能有控制器限制或权限不足，尝试下一个
        if not moved:
            remaining.append(pid_str)
    return remaining


def _remove_cgroup_dir(group: Path, capabilities: dict[str, Any]) -> dict[str, Any]:
    """迁移残留进程后删除任务 cgroup 目录；无法迁移或删除时记录证据。"""
    remaining = _evacuate_cgroup_procs(group, [capabilities.get("mount"), capabilities.get("base")])
    result: dict[str, Any] = {"path": str(group), "removed": False}
    try:
        os.rmdir(str(group))
        result["removed"] = True
    except OSError as exc:
        result["reason"] = str(exc)  # EBUSY=仍有进程或子组，记录但不阻塞
    if remaining:
        result["remaining_pids"] = remaining
    return result


def cgroup_remove(task_dir: Path, scheduler: dict[str, Any]) -> dict[str, Any]:
    """清理任务 cgroup v2 目录：迁移残留进程后 rmdir。

    cgroup v2 要求组内无进程时才能删除。优先把残留进程迁回 cgroup2 根组，
    再尝试 CGROUP_BASE；仍失败则保留目录并记录原因，不阻塞任务收尾。
    """
    capabilities = cgroup_capabilities(scheduler)
    base = capabilities.get("base")
    if not base:
        return {"requested": True, "removed": False, "path": None, "reason": capabilities.get("reason") or "cgroup v2 不可用，跳过清理"}
    group = Path(base) / "{}{}".format(CGROUP_DIR_PREFIX, task_dir.name)
    if not group.is_dir():
        return {"requested": True, "removed": True, "path": str(group), "reason": "cgroup 目录不存在"}
    result = _remove_cgroup_dir(group, capabilities)
    result["requested"] = True
    return result


def cgroup_cleanup_all(scheduler: dict[str, Any]) -> list[dict[str, Any]]:
    """清理 CGROUP_BASE 下所有 image-migration- 前缀的残留 cgroup 目录。

    在控制器退出时调用，确保不因异常退出泄漏 cgroup 目录；只扫描已配置的
    基础目录，避免触碰无关 cgroup。
    """
    capabilities = cgroup_capabilities(scheduler)
    base = capabilities.get("base")
    if not base or not Path(base).is_dir():
        return []
    return [
        _remove_cgroup_dir(entry, capabilities)
        for entry in sorted(Path(base).iterdir())
        if entry.name.startswith(CGROUP_DIR_PREFIX) and entry.is_dir()
    ]


def docker_inspect_host_config(container_id: str) -> dict[str, Any]:
    """读取 Docker 已接受的 HostConfig 资源配置，验证实际生效值而非仅相信调用方参数。"""
    code, output = command_output(["docker", "inspect", "--format", "{{json .HostConfig}}", container_id], timeout=15)
    if code != 0:
        return {"available": False, "reason": redact_text(output[-1000:])}
    try:
        host_config = json.loads(output)
    except json.JSONDecodeError:
        return {"available": False, "reason": "docker inspect 未返回合法 HostConfig JSON"}
    return {"available": True, "container_id": container_id, "cpu_quota": host_config.get("CpuQuota"), "cpu_period": host_config.get("CpuPeriod"), "memory_bytes": host_config.get("Memory"), "memory_swap_bytes": host_config.get("MemorySwap"), "pids_limit": host_config.get("PidsLimit")}


def docker_container_stats(container_id: str) -> dict[str, Any]:
    """采样单个容器的运行用量（内存/CPU/PID）；Docker 不可用时保留原因，不伪造峰值。"""
    code, output = command_output(["docker", "stats", "--no-stream", "--format", "{{json .}}", container_id], timeout=15)
    if code != 0:
        return {"available": False, "reason": redact_text(output[-500:])}
    try:
        data = json.loads(output.splitlines()[-1])
    except (IndexError, json.JSONDecodeError):
        return {"available": False, "reason": "docker stats 未返回合法 JSON"}
    memory = str(data.get("MemUsage", "")).split(" / ", 1)[0]
    def parse_size_mb(value: str) -> Optional[float]:
        match = re.fullmatch(r"([0-9.]+)(B|KiB|MiB|GiB|kB|MB|GB)?", value.strip())
        if not match:
            return None
        number, unit = float(match.group(1)), match.group(2) or "B"
        factors = {"B": 1 / 1024 / 1024, "KiB": 1 / 1024, "MiB": 1, "GiB": 1024, "kB": 1 / 1000, "MB": 1000 / 1024, "GB": 1000 * 1000 / 1024}
        return round(number * factors[unit], 3)
    cpu_match = re.fullmatch(r"([0-9.]+)%", str(data.get("CPUPerc", "")).strip())
    pids = data.get("PIDs")
    return {"available": True, "memory_usage_mb": parse_size_mb(memory), "cpu_percent": float(cpu_match.group(1)) if cpu_match else None, "pids": int(pids) if str(pids).isdigit() else None}


def extract_agent_session_id(handle: ExecutionHandle) -> Optional[str]:
    """从 Agent stdout JSONL 日志中提取第一个 sessionID。

    OpenCode 等 CLI 以 JSONL 事件流输出到 stdout，每条事件包含
    ``"sessionID":"ses_xxx"``。控制器在任务启动后短暂延迟或任务结束时
    调用此函数提取，保证 Worker 报告和汇总报告可追溯 Agent 会话。
    """
    if not handle.stdout_path or not Path(handle.stdout_path).is_file():
        return None
    try:
        # 从文件头部扫描；sessionID 通常出现在前几条事件中
        with open(handle.stdout_path, "r", encoding="utf-8", errors="replace") as f:
            for i, line in enumerate(f):
                if len(line) > 1_000_000:  # 防御异常长行
                    continue
                match = _SESSION_ID_PATTERN.search(line)
                if match:
                    return match.group(1)
                # OpenCode JSONL 中 sessionID 通常在前 200 行出现；
                # 超过后停止扫描，避免大文件全量遍历影响控制器性能。
                if i > 200:
                    break
    except OSError:
        pass
    return None


def extract_agent_session_id_from_log(stdout_path: Optional[str]) -> Optional[str]:
    """从给定路径的日志文件中提取 session ID（无需 ExecutionHandle）。"""
    if not stdout_path or not Path(stdout_path).is_file():
        return None
    try:
        with open(stdout_path, "r", encoding="utf-8", errors="replace") as f:
            for i, line in enumerate(f):
                if len(line) > 1_000_000:
                    continue
                match = _SESSION_ID_PATTERN.search(line)
                if match:
                    return match.group(1)
                # 优化：sessionID 在 OpenCode JSONL 中通常在前 50 行出现
                if i > 200:
                    break
    except OSError:
        pass
    return None


def docker_preflight() -> dict[str, Any]:
    """Docker/Buildx/ARM64 构建能力前置门禁检查，返回每项检查的 ok/evidence。"""
    checks = {}
    for name, command in {"docker_cli": ["docker", "--version"], "docker_daemon": ["docker", "info", "--format", "{{.ServerVersion}}"], "buildx": ["docker", "buildx", "version"], "buildx_builder_list": ["docker", "buildx", "ls"]}.items():
        code, output = command_output(command)
        checks[name] = {"ok": code == 0, "evidence": redact_text(output[:1000])}
    # 前置门禁只读取当前 builder 的能力；--bootstrap 可能在 Docker Desktop 正常运行时
    # 因拉取或启动 BuildKit 辅助组件长时间阻塞，且不属于只读预检应产生的副作用。
    code, output = command_output(["docker", "buildx", "inspect"], timeout=60)
    platform_match = re.search(r"Platforms:\s*(.+)", output)
    platforms = platform_match.group(1) if platform_match else ""
    checks["arm64_build_capability"] = {"ok": code == 0 and "linux/arm64" in platforms, "evidence": redact_text(output[:1000]), "platforms": platforms}
    return checks


def configured_network_preflight(config: dict[str, Any]) -> list[dict[str, Any]]:
    """检查显式配置的 Registry/Git/依赖源可解析性，不猜测未声明的服务。"""
    endpoints = config.get("preflight", {}).get("network_endpoints", [])
    if not isinstance(endpoints, list):
        raise ConfigurationError("preflight.network_endpoints 必须是字符串数组")
    results = []
    for endpoint in endpoints:
        if not isinstance(endpoint, str) or not endpoint.strip():
            raise ConfigurationError("preflight.network_endpoints 必须是非空字符串数组")
        host = endpoint.split(":", 1)[0].strip()
        try:
            addresses = sorted({item[4][0] for item in socket.getaddrinfo(host, None)})
            results.append({"endpoint": endpoint, "ok": True, "resolved_addresses": addresses})
        except socket.gaierror as exc:
            results.append({"endpoint": endpoint, "ok": False, "error": str(exc)})
    return results


def dependency_entries(plan: Any) -> list[dict[str, Any]]:
    entries = plan if isinstance(plan, list) else plan.get("dependencies", []) if isinstance(plan, dict) else []
    if not isinstance(entries, list):
        raise ConfigurationError("dependency_acquisition_plan.dependencies 必须是数组")
    if not all(isinstance(entry, dict) for entry in entries):
        raise ConfigurationError("dependency_acquisition_plan 的每一项必须是对象")
    return entries


def dependency_entries_for_task(plan: Any, task: SingleImageTask, dependency: Optional[str] = None) -> list[dict[str, Any]]:
    """返回任务专属及明确共享的依赖；未声明归属的旧格式仅可用于共享 BuildKit runtime。"""
    matched = []
    for entry in dependency_entries(plan):
        if dependency is not None and entry.get("dependency") != dependency:
            continue
        scope = entry.get("task_id", "shared" if entry.get("dependency") == "buildkit_runtime" else None)
        if scope not in {"shared", task.task_id}:
            continue
        if scope is None:
            raise ConfigurationError("依赖项必须声明 task_id 或 shared: {}".format(entry.get("dependency", "unknown")))
        matched.append(entry)
    return matched


def dependency_candidates(entry: dict[str, Any]) -> list[dict[str, str]]:
    """保留用户确认的候选顺序并去重，不擅自补充 Registry 或改变回退顺序。"""
    raw_candidates: list[Any] = [{"source": entry.get("source"), "reference": entry.get("reference")}]
    raw_candidates.extend(entry.get("allowed_candidates", []))
    candidates: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for raw in raw_candidates:
        item = {"source": "remote", "reference": raw} if isinstance(raw, str) else raw
        if not isinstance(item, dict):
            continue
        source, reference = item.get("source", "remote"), item.get("reference", item.get("image"))
        if source not in {"local", "remote"} or not isinstance(reference, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/:@-]{0,511}", reference):
            raise ConfigurationError("依赖候选项必须包含 source(local/remote) 和合法 reference")
        candidate = {"source": source, "reference": reference}
        identity = (source, reference)
        if identity not in seen:
            candidates.append(candidate)
            seen.add(identity)
    if not candidates:
        raise ConfigurationError("依赖项未声明任何候选来源")
    return candidates


def buildkit_runtime_probe(plan: Any, task: Optional[SingleImageTask] = None) -> dict[str, Any]:
    """按已确认候选顺序检查共享或任务专属的 BuildKit 运行镜像。"""
    entries = dependency_entries(plan) if task is None else dependency_entries_for_task(plan, task, "buildkit_runtime")
    entry = next((item for item in entries if item.get("dependency") == "buildkit_runtime"), None)
    if entry is None:
        return {"status": "plan_missing", "attempts": [], "selected": None}
    attempts = []
    for candidate in dependency_candidates(entry):
        reference = candidate["reference"]
        code, output = command_output(["docker", "image", "inspect", reference], timeout=15)
        attempts.append({"source": candidate["source"], "reference": reference, "operation": "docker image inspect", "returncode": code, "result": "local_available" if code == 0 else "local_missing", "evidence": redact_text(output[:1000])})
        if code == 0:
            return {"status": "local_available", "attempts": attempts, "selected": candidate}
        if candidate["source"] == "remote":
            code, output = command_output(["docker", "manifest", "inspect", reference], timeout=30)
            text = output.lower()
            result = "reachable" if code == 0 else "authentication_required" if any(token in text for token in ("401", "403", "unauthorized", "denied")) else "not_found" if any(token in text for token in ("manifest unknown", "name unknown", "not found")) else "unreachable"
            attempts.append({"source": "remote", "reference": reference, "operation": "docker manifest inspect", "returncode": code, "result": result, "evidence": redact_text(output[:1000])})
            if result == "reachable":
                return {"status": "remote_reachable", "attempts": attempts, "selected": candidate}
    return {"status": "unavailable", "attempts": attempts, "selected": None}


def materialize_buildkit_runtime(probe: dict[str, Any]) -> dict[str, Any]:
    """仅在用户已确认并通过预检后，由控制器拉取已选远程依赖，禁止 Worker 隐式拉取。"""
    selected = probe.get("selected")
    if not isinstance(selected, dict) or not isinstance(selected.get("reference"), str):
        raise ConfigurationError("没有可用的 BuildKit 运行镜像来源")
    if probe.get("status") == "local_available":
        return probe
    if probe.get("status") != "remote_reachable":
        raise ConfigurationError("BuildKit 运行镜像预检未通过")
    code, output = command_output(["docker", "pull", selected["reference"]], timeout=600)
    result = "local_available" if code == 0 else "pull_failed"
    probe = {**probe, "status": result, "materialization": {"operation": "docker pull", "reference": selected["reference"], "returncode": code, "evidence": redact_text(output[-2000:])}}
    if code != 0:
        raise ConfigurationError("无法获取已确认的 BuildKit 运行镜像: {}".format(selected["reference"]))
    return probe


def task_registry_probe(task: SingleImageTask, plan: Any) -> dict[str, Any]:
    """按用户确认顺序检查源镜像：本地优先，远程候选失败后才回退下一候选。"""
    entries = dependency_entries_for_task(plan, task, "source_image")
    if len(entries) != 1:
        return {"status": "plan_missing" if not entries else "plan_ambiguous", "attempts": [], "selected": None, "evidence": "源镜像必须为该任务声明唯一 dependency=source_image 项"}
    entry = entries[0]
    candidates = dependency_candidates(entry)
    if candidates[0]["reference"] != task.source_image:
        return {"status": "plan_mismatch", "attempts": [], "selected": None, "evidence": "源镜像任务字段与已确认 dependency_acquisition_plan 不一致"}
    attempts = []
    for candidate in candidates:
        reference = candidate["reference"]
        code, output = command_output(["docker", "image", "inspect", reference], timeout=15)
        attempts.append({"source": candidate["source"], "reference": reference, "operation": "docker image inspect", "returncode": code, "result": "local_available" if code == 0 else "local_missing", "evidence": redact_text(output[:1000])})
        if code == 0:
            return {"status": "local_available", "attempts": attempts, "selected": candidate, "evidence": attempts[-1]["evidence"]}
        if candidate["source"] == "remote":
            code, output = command_output(["docker", "manifest", "inspect", reference], timeout=30)
            text = output.lower()
            status = "reachable" if code == 0 else "authentication_required" if any(token in text for token in ("401", "403", "unauthorized", "denied")) else "not_found" if any(token in text for token in ("manifest unknown", "name unknown", "not found")) else "unreachable"
            attempts.append({"source": "remote", "reference": reference, "operation": "docker manifest inspect", "returncode": code, "result": status, "evidence": redact_text(output[:1000])})
            if status == "reachable":
                return {"status": status, "attempts": attempts, "selected": candidate, "evidence": attempts[-1]["evidence"]}
    return {"status": "local_closure_missing" if all(candidate["source"] == "local" for candidate in candidates) else "unavailable", "attempts": attempts, "selected": None, "evidence": attempts[-1]["evidence"] if attempts else "无候选来源"}


def dockerfile_dependency_preflight(task: SingleImageTask, plan: Any) -> dict[str, Any]:
    """检查 Dockerfile 的基础镜像与联网安装动作是否符合已确认的依赖计划。

    用户声明了什么来源，就按什么来源执行。本地闭包（所有依赖 source:local）只是
    A-F 来源模型中的一种，不是唯一模式。预检只做静态校验：
    - 本地闭包模式：每个 FROM 基础镜像必须已声明 base_image 且本机确实存在
    - 远程允许模式：按用户声明的候选来源执行，预检不阻断，Worker 构建时按计划联网拉取
    """
    if not task.build_context:
        return {"mode": "not_applicable", "base_images": [], "network_sensitive_lines": [], "errors": []}
    dockerfile = Path(task.build_context).expanduser() / "Dockerfile"
    if not dockerfile.is_file():
        return {"mode": "not_applicable", "base_images": [], "network_sensitive_lines": [], "errors": []}
    content = dockerfile.read_text(encoding="utf-8", errors="replace")
    base_images = [match.group(1) for match in DOCKERFILE_FROM_PATTERN.finditer(content) if match.group(1).lower() != "scratch"]
    network_sensitive_lines = [line.strip() for line in content.splitlines() if DOCKERFILE_NETWORK_PATTERN.search(line)]
    entries = dependency_entries_for_task(plan, task)
    local_only = all(candidate["source"] == "local" for entry in entries for candidate in dependency_candidates(entry))
    errors: list[str] = []
    inspected: list[dict[str, Any]] = []
    if local_only:
        # 本地闭包模式：用户声明所有依赖已在本机，只验证确实存在。
        base_entries = dependency_entries_for_task(plan, task, "base_image")
        for image in base_images:
            matching = [entry for entry in base_entries if any(candidate["reference"] == image for candidate in dependency_candidates(entry))]
            if len(matching) != 1:
                errors.append("Dockerfile 基础镜像 {} 未声明为本机已准备的 base_image 依赖".format(image))
                continue
            code, output = command_output(["docker", "image", "inspect", image], timeout=15)
            inspected.append({"reference": image, "operation": "docker image inspect", "returncode": code, "result": "local_available" if code == 0 else "local_closure_missing", "evidence": redact_text(output[:1000])})
            if code != 0:
                errors.append("本机缺少 Dockerfile 基础镜像 {}".format(image))
        if network_sensitive_lines:
            errors.append("本地闭包模式下 Dockerfile 包含可能联网下载依赖的 RUN 指令，请确认这些依赖已在构建上下文中")
    else:
        # 远程允许模式：用户已声明远程来源，预检不阻断；Worker 按计划联网拉取。
        for image in base_images:
            code, output = command_output(["docker", "image", "inspect", image], timeout=15)
            inspected.append({"reference": image, "operation": "docker image inspect", "returncode": code, "result": "local_available" if code == 0 else "will_fetch_remotely", "evidence": redact_text(output[:1000])})
    return {"mode": "local_only" if local_only else "remote_allowed", "base_images": base_images, "network_sensitive_lines": network_sensitive_lines, "inspected": inspected, "errors": errors}


def dynamic_port_mapping(container_port: str) -> str:
    """返回由 Docker 在容器启动时分配宿主机端口的映射说明。

    不在控制器中“探测后释放”端口，避免端口被其他进程抢占。实际端口应由
    单任务 Agent 在 docker run 成功后通过 docker inspect/docker port 写入 task-execution-status.json。
    """
    port = container_port.split("/", 1)[0]
    protocol = container_port.split("/", 1)[1] if "/" in container_port else "tcp"
    return "127.0.0.1::{}{}".format(port, "/" + protocol if protocol != "tcp" else "")


def builder_name_for(task: SingleImageTask) -> str:
    return "imgmig-{}".format(_TASK_ID_SANITIZER.sub("-", task.task_id.lower())[:45])


def validate_task_input_path(value: str, label: str, *, directory: bool = False) -> None:
    path = Path(value).expanduser()
    if path.is_symlink() or not path.exists() or (directory and not path.is_dir()) or (not directory and not path.is_file()):
        expected = "目录" if directory else "普通文件"
        raise ConfigurationError("{}必须存在且为非符号链接的{}: {}".format(label, expected, redact_text(value)))


def validate_build_context_tree(source: Path) -> None:
    """拒绝构建上下文的符号链接，防止 Agent 经上下文读取任务外文件。"""
    seen = 0
    for root, directories, files in os.walk(source, followlinks=False):
        for name in directories + files:
            seen += 1
            if seen > 100000:
                raise ConfigurationError("构建上下文文件数量超过 100000，拒绝处理以防资源耗尽")
            if (Path(root) / name).is_symlink():
                raise ConfigurationError("构建上下文不允许符号链接: " + redact_text(str(Path(root) / name)))


def build_batch_preflight_plan(tasks: list[SingleImageTask], config: dict[str, Any], run_dir: Path, dependency_plan: Any = None) -> dict[str, Any]:
    """本次运行的统一前置门禁：集中给出可派发性、冲突和需授权的宿主机变更。"""
    docker = docker_preflight()
    resources = detect_resources(run_dir)
    network = configured_network_preflight(config)
    buildkit_runtime = buildkit_runtime_probe(dependency_plan)
    capacity = calculate_safe_workers(resources, config.get("scheduler", {}))
    existing_ports: set[str] = set()
    task_results = []

    for task in tasks:
        errors, warnings = [], []
        for label, value, directory in (("dockerfile_path", task.dockerfile_path, False), ("build_context", task.build_context, True), ("collected_data_path", task.collected_data_path, False)):
            if value:
                try:
                    validate_task_input_path(value, label, directory=directory)
                    if label == "build_context":
                        validate_build_context_tree(Path(value).expanduser())
                except ConfigurationError as exc:
                    errors.append(str(exc))
        overlap = sorted(existing_ports.intersection(task.host_ports))
        if overlap:
            errors.append("固定验证端口冲突: " + ", ".join(overlap))
        existing_ports.update(task.host_ports)
        registry = task_registry_probe(task, dependency_plan)
        if registry["status"] not in {"reachable", "local_available"}:
            errors.append("源镜像预检: {}".format(registry["status"]))
        closure = dockerfile_dependency_preflight(task, dependency_plan)
        errors.extend(closure["errors"])
        if buildkit_runtime["status"] not in {"local_available", "remote_reachable"}:
            errors.append("BuildKit 运行镜像预检: {}".format(buildkit_runtime["status"]))
        task_results.append({"task_id": task.task_id, "eligible": not errors, "errors": errors, "warnings": warnings, "registry": registry, "dependency_closure": closure, "validation_port_strategy": "fixed" if task.host_ports else "docker_dynamic_at_container_start", "requested_container_ports": task.host_ports or ["由任务 Agent 根据验证要求声明"]})
    changes = config.get("preflight", {}).get("proposed_system_changes", [])
    if not isinstance(changes, list):
        raise ConfigurationError("preflight.proposed_system_changes 必须是数组")
    for change in changes:
        if not isinstance(change, dict) or not isinstance(change.get("command"), list):
            raise ConfigurationError("每个 proposed_system_changes 项必须包含 command 参数数组")
        validate_command(change["command"])
    cgroup = cgroup_capabilities(config.get("scheduler", {}))
    return {
        "created_at": time.time(),
        "dependency_acquisition_plan": dependency_plan,
        "dependency_plan_fingerprint": dependency_plan_fingerprint(dependency_plan),
        "docker": docker,
        "buildkit_runtime": buildkit_runtime,
        "resources": resources,
        "capacity": capacity,
        "network": network,
        "cgroup": cgroup,
        "tasks": task_results,
        "proposed_system_changes": changes,
        "ready_for_confirmation": all(item["eligible"] for item in task_results) and all(item["ok"] for item in docker.values()) and not capacity["rejected_request"],
    }


def execute_authorized_system_changes(confirmation: dict[str, Any], run_dir: Path) -> list[dict[str, Any]]:
    if not confirmation.get("system_change_authorized"):
        return []
    changes = confirmation.get("authorized_system_changes", [])
    if not isinstance(changes, list):
        raise ConfigurationError("authorized_system_changes 必须是数组")
    results = []
    for change in changes:
        if not isinstance(change, dict) or not isinstance(change.get("command"), list):
            raise ConfigurationError("已授权系统变更必须包含 command 参数数组")
        command = validate_command(change["command"])
        timeout_sec = change.get("timeout_sec", 120)
        if not isinstance(timeout_sec, int) or not 1 <= timeout_sec <= 3600:
            raise ConfigurationError("系统变更 timeout_sec 必须是 1 至 3600 的整数")
        code, output = command_output(command, timeout=timeout_sec)
        impact = change.get("impact")
        if impact is not None:
            validate_text(impact, "系统变更 impact")
        results.append({"command": redact(command), "impact": impact, "returncode": code, "output_redacted": redact_text(output[-2000:]), "executed_at": time.time()})
        if code != 0:
            atomic_json(run_dir / "authorized-system-changes.json", results)
            raise ConfigurationError("已授权系统变更执行失败，停止批次；详见 authorized-system-changes.json")
    atomic_json(run_dir / "authorized-system-changes.json", results)
    return results


def calculate_safe_workers(resources: dict[str, Any], scheduler: dict[str, Any]) -> dict[str, Any]:
    """基于宿主机资源和单任务预算计算安全 Worker 上限。\n    预留 20% CPU + 25% 内存给 OS/Docker/BuildKit；并发上限由资源容量计算决定。\n    返回 safe_limit、actual_worker_count、rejected_request 等。"""
    configured = scheduler.get("WORKER_COUNT")
    if configured is not None and (not isinstance(configured, int) or configured < 1):
        raise ConfigurationError("WORKER_COUNT 必须是正整数")
    cpu_per_task = int(scheduler.get("TASK_CPU_LIMIT", DEFAULT_TASK_CPU))
    memory_per_task = int(scheduler.get("TASK_MEMORY_LIMIT_MB", DEFAULT_TASK_MEMORY_MB))
    disk_per_task = int(scheduler.get("TASK_DISK_LIMIT_MB", DEFAULT_TASK_DISK_MB))
    if min(cpu_per_task, memory_per_task, disk_per_task) < 1:
        raise ConfigurationError("单任务 CPU、内存和磁盘预算必须为正整数")
    reserved_cpu = max(2, math.ceil(resources["cpu"] * 0.20))
    reserved_memory = max(4096, math.ceil(resources["memory_total_mb"] * 0.25))
    limits = {"cpu": max(0, (resources["cpu"] - reserved_cpu) // cpu_per_task), "memory": max(0, (resources["memory_available_mb"] - reserved_memory) // memory_per_task), "disk": max(0, resources["disk_free_mb"] // disk_per_task)}
    safe = min(limits.values())
    if safe < 1:
        raise ConfigurationError("预检资源不足以运行一个任务：须为宿主机、Docker 与 BuildKit 保留资源")
    requested = configured if configured is not None else safe
    return {"requested_worker_count": configured, "safe_limit": safe, "actual_worker_count": min(requested, safe), "rejected_request": configured is not None and configured > safe, "limits": limits, "reserved": {"cpu": reserved_cpu, "memory_mb": reserved_memory}, "task_budget": {"cpu": cpu_per_task, "memory_mb": memory_per_task, "disk_mb": disk_per_task}}


def latest_mtime(path: Path) -> float:
    """返回文件或目录树的最新修改时间；缺失路径不构成进展。"""
    try:
        latest = path.stat().st_mtime
        if path.is_dir():
            for child in path.rglob("*"):
                try:
                    latest = max(latest, child.stat().st_mtime)
                except OSError:
                    continue
        return latest
    except OSError:
        return 0.0


def log_tail(handle: ExecutionHandle, limit: int = 10000) -> str:
    """按字节截取 stdout/stderr 日志尾部并脱敏，避免超大 JSON 事件流造成控制器内存压力。"""
    chunks = []
    for path in (handle.stderr_path, handle.stdout_path):
        if path:
            try:
                with Path(path).open("rb") as stream:
                    stream.seek(0, os.SEEK_END)
                    stream.seek(max(0, stream.tell() - limit))
                    chunks.append(stream.read().decode("utf-8", errors="replace"))
            except OSError:
                pass
    # 剥离 ANSI 控制序列，防御日志注入（恶意 Agent 可通过 stdout 注入终端控制符）
    return _ANSI_ESCAPE_PATTERN.sub("", redact_text("\n".join(chunks)))


def retry_evidence(task_dir: Path, handle: ExecutionHandle) -> str:
    """合并 Agent 日志和 Agent 写入的服务响应证据，以便可靠遵从 Retry-After。"""
    chunks = [log_tail(handle)]
    evidence_path = task_dir / EXTERNAL_SERVICE_RETRY_EVIDENCE_FILE
    try:
        chunks.append(evidence_path.read_text(encoding="utf-8", errors="replace")[-10000:])
    except OSError:
        pass
    return redact_text("\n".join(chunks))


def parse_retry_after(log_text: str, now: Optional[float] = None) -> Optional[float]:
    """从结构化日志/HTTP 响应头提取 Retry-After 秒数或 HTTP-date，非法值安全忽略。"""
    match = RETRY_AFTER_PATTERN.search(log_text)
    if not match:
        return None
    value = match.group(1).strip("'\"")
    try:
        return max(0.0, float(value))
    except ValueError:
        try:
            target = parsedate_to_datetime(value)
            if target.tzinfo is None:
                target = target.replace(tzinfo=timezone.utc)
            return max(0.0, target.timestamp() - (now or time.time()))
        except (TypeError, ValueError, IndexError):
            return None


def retry_delay_sec(attempt: int, evidence: str) -> float:
    """计算重试等待秒数：优先遵从服务端 Retry-After（最多 1 小时），否则指数退避 + 随机抖动。"""
    server_delay = parse_retry_after(evidence)
    if server_delay is not None:
        return min(3600.0, server_delay)
    return min(300.0, 5.0 * (2 ** max(0, attempt - 1)) + random.uniform(0, 2.0))


def diagnose_execution(handle: ExecutionHandle, trigger: str, started_at: float, progress_at: float) -> dict[str, Any]:
    """基于可审计证据给出疑似原因，不会将推断伪装成确定根因。"""
    tail = log_tail(handle)
    evidence = tail.lower()
    category, explanation = "UNKNOWN_NO_PROGRESS", "控制器仅观察到无新日志/工件，无法从进程状态可靠推断业务根因。"
    for candidate, patterns, candidate_explanation in DIAGNOSIS_PATTERNS:
        if any(pattern in evidence for pattern in patterns):
            category, explanation = candidate, candidate_explanation
            break
    now = time.time()
    return {"trigger": trigger, "classification": category, "confidence": "suspected" if category != "UNKNOWN_NO_PROGRESS" else "unknown", "explanation": explanation, "elapsed_sec": round(now - started_at, 3), "no_progress_sec": round(now - progress_at, 3), "log_tail_redacted": tail[-4000:], "observed_at": now}


def classify_failure(exit_code: Optional[int], handle: ExecutionHandle) -> tuple[str, bool]:
    """根据退出码和日志证据分类失败原因，返回 (reason, retryable)。\n    401/403 不可重试；429/5xx/网络错误可重试。"""
    evidence = log_tail(handle).lower()
    if "401" in evidence or "403" in evidence or "unauthorized" in evidence or "denied" in evidence:
        return "REGISTRY_UNAUTHORIZED", False
    if any(pattern in evidence for pattern in RETRYABLE_PATTERNS):
        return "TRANSIENT_EXTERNAL_SERVICE", True
    return "AGENT_EXIT_{}".format(exit_code), False


class BatchMigrationController:
    """批量迁移控制器核心类。负责统一前置门禁、Worker 调度、任务派发/回收/补位、\n    超时/取消/重试/恢复、资源监控和汇总报告生成。"""
    def __init__(self, tasks: list[SingleImageTask], config: dict[str, Any], run_dir: Path, adapter: AgentAdapter, interactive: bool, intervention_policy: str, resume: bool, confirmation: dict[str, Any]):
        self.tasks, self.config, self.run_dir, self.adapter = tasks, config, run_dir, adapter
        self.interactive, self.intervention_policy, self.resume, self.confirmation = interactive, intervention_policy, resume, confirmation
        self.scheduler = config.get("scheduler", {})
        self.running: dict[str, ExecutionHandle] = {}
        self.started: dict[str, float] = {}
        self.progress_at: dict[str, float] = {}
        self.worker_limit = 1
        self.paused = False
        self.lock_file: Optional[Any] = None
        self.progress_fingerprints: dict[str, str] = {}
        self.backend_probe_at: dict[str, float] = {}
        self.backend_probe_interval: dict[str, float] = {}
        self.merged_duplicates: list[dict[str, str]] = []
        self.task_resource_peaks: dict[str, dict[str, Any]] = {}
        self.task_container_peaks: dict[str, dict[str, dict[str, Any]]] = {}
        self.task_resource_events: dict[str, list[dict[str, Any]]] = {}

    def next_worker_id(self) -> int:
        """返回空闲的稳定 Worker 编号；一个编号同一时刻只绑定一个 Agent 进程。"""
        busy = {handle.worker_id for handle in self.running.values()}
        return next(worker_id for worker_id in range(1, self.worker_limit + 1) if worker_id not in busy)

    def initialize(self) -> None:
        """控制器初始化：创建运行目录、获取锁、恢复、合并重复任务、校验、预检、\n        执行授权系统变更、确认门禁已通过。"""
        self.run_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.acquire_lock()
        self.restore_if_requested()
        self.merge_equivalent_tasks()
        self.validate_tasks()
        plan_fingerprint = self.confirmation.get("dependency_plan_fingerprint")
        if not isinstance(plan_fingerprint, str):
            raise ConfigurationError("确认记录缺少 dependency_plan_fingerprint")
        prior_preflight_path = self.run_dir / "batch-preflight-plan.json"
        try:
            prior_preflight = load_data(prior_preflight_path)
        except (OSError, json.JSONDecodeError, ConfigurationError) as exc:
            raise ConfigurationError("启动前必须保留并展示 --preflight-only 生成的 batch-preflight-plan.json") from exc
        if not isinstance(prior_preflight, dict) or prior_preflight.get("dependency_plan_fingerprint") != plan_fingerprint:
            raise ConfigurationError("确认记录与已展示的预检计划依赖指纹不一致；请重新执行 --preflight-only")
        preflight = build_batch_preflight_plan(self.tasks, self.config, self.run_dir, self.confirmation.get("dependency_acquisition_plan"))
        preflight["dependency_plan_fingerprint"] = plan_fingerprint
        agent = self.adapter.validate_environment()
        preflight["agent"] = dataclasses.asdict(agent)
        preflight["docker_runtime"] = docker_runtime_metrics()
        atomic_json(self.run_dir / "batch-preflight-plan.json", preflight)
        self.execute_and_recheck_authorized_changes(preflight)
        docker, capacity = preflight["docker"], preflight["capacity"]
        if not agent.available:
            raise ConfigurationError("无可用 Agent：{}。请优先安装/配置 OpenCode，或配置已验证 Agent 服务。".format(agent.evidence))
        if self.confirmation.get("preflight_plan_confirmed") is not True:
            raise ConfigurationError("本次运行的统一前置门禁计划尚未确认；请展示 batch-preflight-plan.json 并在确认记录写入 preflight_plan_confirmed=true")
        blocked_tasks = [item["task_id"] for item in preflight["tasks"] if not item["eligible"]]
        if blocked_tasks:
            raise ConfigurationError("存在未通过统一前置门禁的任务: " + ", ".join(blocked_tasks))
        failed_docker = [name for name, item in docker.items() if not item["ok"]]
        if failed_docker:
            raise ConfigurationError("Docker/Buildx 预检失败: " + ", ".join(failed_docker))
        if capacity["rejected_request"]:
            raise ConfigurationError("请求 WORKER_COUNT={} 超过资源安全上限 {}，拒绝执行；请确认不大于该上限的值".format(capacity["requested_worker_count"], capacity["safe_limit"]))
        self.worker_limit = capacity["actual_worker_count"]
        snapshot = {"confirmation": self.confirmation, "config": self.config, "preflight": preflight, "preflight_capacity": capacity, "agent": dataclasses.asdict(agent), "created_at": time.time()}
        atomic_json(self.run_dir / "config.snapshot.json", snapshot)
        self.prepare_tasks()
        self.save_state()

    def acquire_lock(self) -> None:
        self.lock_file = (self.run_dir / ".controller.lock").open("a+")
        try:
            fcntl.flock(self.lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ConfigurationError("该运行目录已有控制器在运行") from exc

    def restore_if_requested(self) -> None:
        state_path = self.run_dir / "state.json"
        if not self.resume or not state_path.exists():
            return
        # 安全校验：拒绝跟随符号链接读取状态文件，防止符号链接指向敏感文件
        if state_path.is_symlink() or not state_path.is_file():
            raise ConfigurationError("state.json 必须是普通文件，禁止符号链接")
        snapshot_path = self.run_dir / "config.snapshot.json"
        if snapshot_path.exists():
            if snapshot_path.is_symlink() or not snapshot_path.is_file():
                raise ConfigurationError("config.snapshot.json 必须是普通文件，禁止符号链接")
            snapshot = json.loads(snapshot_path.read_text(encoding="utf-8"))
            prior = snapshot.get("confirmation", {})
            immutable = ("task_source", "dependency_acquisition_plan", "allow_test_skip", "build_net_ctx", "BUILD_TIMEOUT_MIN", "WORKER_STALL_TIMEOUT_MIN", "MAX_RETRY", "WORKER_COUNT", "intervention_policy", "agent_preference")
            changed = [key for key in immutable if prior.get(key) != self.confirmation.get(key)]
            if changed:
                raise ConfigurationError("断点恢复的确认参数已变化，拒绝继续: " + ", ".join(changed))
        raw = json.loads(state_path.read_text(encoding="utf-8"))
        saved = {item["task_id"]: SingleImageTask.from_dict(item) for item in raw.get("tasks", [])}
        retry_task_ids = set(self.confirmation.get("resume_retry_task_ids", []))
        unknown_retry_tasks = retry_task_ids.difference(saved)
        if unknown_retry_tasks:
            raise ConfigurationError("恢复重试请求包含不存在的 task_id: " + ", ".join(sorted(unknown_retry_tasks)))
        for index, task in enumerate(self.tasks):
            if task.task_id not in saved:
                continue
            restored = saved[task.task_id]
            if self.validate_report(restored):
                # 报告是 Worker 成功交付的事实来源；控制器异常中断前可能尚未来得及持久化 SUCCESS。
                restored.state = TaskState.SUCCESS
                restored.failure_reason = None
                restored.intervention = None
                self.tasks[index] = restored
                # 同步最终任务工件，避免恢复后汇总状态与 task-final-result.json 不一致。
                atomic_json(self.task_dir(restored) / TASK_FINAL_RESULT_FILE, restored.to_dict())
            elif restored.state in {TaskState.FAILED, TaskState.BLOCKED, TaskState.TIMEOUT, TaskState.CANCELLED, TaskState.SKIPPED}:
                if restored.task_id in retry_task_ids:
                    previous_state, previous_reason = restored.state.value, restored.failure_reason
                    restored.state = TaskState.PENDING
                    restored.failure_reason = None
                    restored.retry_at = 0.0
                    restored.intervention = None
                    append_jsonl(self.run_dir / "logs" / "controller.log", {"event": "manual_retry_approved", "task_id": restored.task_id, "previous_state": previous_state, "previous_reason": previous_reason, "timestamp": time.time()})
                    self.tasks[index] = restored
                else:
                    self.tasks[index] = restored
            else:
                restored.state = TaskState.PENDING
                self.tasks[index] = restored

    def execute_and_recheck_authorized_changes(self, preflight: dict[str, Any]) -> None:
        proposed = preflight.get("proposed_system_changes", [])
        if not proposed:
            return
        authorized = self.confirmation.get("authorized_system_changes", [])
        if self.confirmation.get("system_change_authorized") is not True:
            raise ConfigurationError("统一前置门禁发现需要系统变更，但确认记录未逐项授权")
        proposed_commands = [item.get("command") for item in proposed]
        authorized_commands = [item.get("command") for item in authorized if isinstance(item, dict)]
        if proposed_commands != authorized_commands:
            raise ConfigurationError("已授权系统变更与 batch-preflight-plan.json 不一致，拒绝执行")
        execute_authorized_system_changes(self.confirmation, self.run_dir)
        refreshed = build_batch_preflight_plan(self.tasks, self.config, self.run_dir, self.confirmation.get("dependency_acquisition_plan"))
        refreshed["agent"] = dataclasses.asdict(self.adapter.validate_environment())
        refreshed["docker_runtime"] = docker_runtime_metrics()
        preflight.clear()
        preflight.update(refreshed)
        atomic_json(self.run_dir / "batch-preflight-plan.json", preflight)

    def merge_equivalent_tasks(self) -> None:
        """完全相同迁移输入仅保留首项，避免同一镜像被重复构建；被合并的任务写入控制器日志和批次汇总。"""
        unique: dict[tuple[Any, ...], SingleImageTask] = {}
        for task in self.tasks:
            key = (task.source_image, task.target_image, task.migration_mode, task.dockerfile_path, task.build_context, task.collected_data_path)
            if key in unique:
                kept_task_id = unique[key].task_id
                self.merged_duplicates.append({"kept_task_id": kept_task_id, "merged_task_id": task.task_id})
                append_jsonl(self.run_dir / "logs" / "controller.log", {"event": "duplicate_task_merged", "kept_task_id": kept_task_id, "merged_task_id": task.task_id, "timestamp": time.time()})
                continue
            unique[key] = task
        self.tasks = list(unique.values())

    def validate_tasks(self) -> None:
        """校验任务间互斥性：task_id/target_image 不重复、固定端口不冲突、目标镜像不得覆盖源镜像。"""
        ids: set[str] = set()
        targets: set[str] = set()
        ports: set[str] = set()
        for task in self.tasks:
            if task.task_id in ids or task.target_image in targets:
                raise ConfigurationError("task_id 或 target_image 重复，批量任务必须互斥")
            if task.target_image == task.source_image:
                raise ConfigurationError("任务 {} 的目标镜像与源镜像相同，构建会覆盖源镜像；请指定不同的 target_image".format(task.task_id))
            ids.add(task.task_id); targets.add(task.target_image)
            overlap = ports.intersection(task.host_ports)
            if overlap:
                raise ConfigurationError("多个任务声明相同固定宿主机端口: " + ", ".join(sorted(overlap)))
            ports.update(task.host_ports)

    def prepare_tasks(self) -> None:
        """为每个任务创建私有目录结构、复制构建上下文副本、分配端口策略和 BuildKit builder 名称。"""
        atomic_json(self.run_dir / "input" / "confirmed-tasks.json", [task.to_dict() for task in self.tasks])
        for task in self.tasks:
            directory = self.task_dir(task)
            dockerfiles_dir = self.task_dockerfiles_dir(task)
            for child in ("stages", "logs", "validation", "build_reports", "build_context"):
                (directory / child).mkdir(parents=True, exist_ok=True, mode=0o700)
            dockerfiles_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            if task.migration_mode == "image_reconstruction":
                (directory / "analysis").mkdir(parents=True, exist_ok=True, mode=0o700)
            workspace = directory / "build_context"
            if task.build_context:
                source = Path(task.build_context).expanduser()
                validate_task_input_path(str(source), "build_context", directory=True)
                validate_build_context_tree(source)
                if not any(workspace.iterdir()):
                    # Python 3.7 没有 shutil.copytree(dirs_exist_ok=)，先移除已创建的空目录再复制
                    workspace.rmdir()
                    shutil.copytree(source, workspace, symlinks=False)
                if task.migration_mode == "image_reconstruction" and (workspace / "offline_resources").exists():
                    raise ConfigurationError("镜像重构构建上下文已包含保留目录 offline_resources，不能与本任务离线提取目录安全合并")
                if task.migration_mode in {"dockerfile", "dockerfile_migration"}:
                    source_dockerfile = workspace / "Dockerfile"
                    if source_dockerfile.is_file():
                        shutil.copy2(source_dockerfile, dockerfiles_dir / "Dockerfile.x86_orig")
                        arm_dockerfile = dockerfiles_dir / "Dockerfile.arm64"
                        if not arm_dockerfile.is_file():
                            shutil.copy2(source_dockerfile, arm_dockerfile)
            workspace.mkdir(parents=True, exist_ok=True, mode=0o700)
            task.build_context_workspace = str(workspace)
            if not task.host_ports and not task.validation_ports:
                task.validation_ports = ["docker_dynamic_at_container_start"]
            task.builder_name = builder_name_for(task)
            atomic_json(directory / TASK_DEFINITION_FILE, task.to_dict())

    def requested_resource_limits(self) -> dict[str, int]:
        return {"cpus": int(self.scheduler.get("TASK_CPU_LIMIT", DEFAULT_TASK_CPU)), "memory_mb": int(self.scheduler.get("TASK_MEMORY_LIMIT_MB", DEFAULT_TASK_MEMORY_MB)), "memory_swap_mb": int(self.scheduler.get("TASK_MEMORY_SWAP_MB", DEFAULT_TASK_MEMORY_MB)), "pids": int(self.scheduler.get("TASK_PIDS_LIMIT", DEFAULT_TASK_PIDS))}

    def builder_container_id(self, builder_name: str) -> Optional[str]:
        # docker-container driver 使用稳定命名；精确过滤避免误采集其他任务的 BuildKit。
        code, output = command_output(["docker", "ps", "-aq", "--filter", "name=^/buildx_buildkit_{}0$".format(builder_name)], timeout=15)
        return output.strip().splitlines()[0] if code == 0 and output.strip() else None

    def builder_actual_resources(self, builder_name: str) -> dict[str, Any]:
        container_id = self.builder_container_id(builder_name)
        if not container_id:
            return {"available": False, "reason": "未找到 docker-container BuildKit 容器"}
        return docker_inspect_host_config(container_id)

    def builder_matches_requested_limits(self, actual: dict[str, Any]) -> tuple[bool, list[str]]:
        requested = self.requested_resource_limits()
        mismatches = []
        if not actual.get("available"):
            return False, [actual.get("reason", "无法读取 BuildKit 容器资源配置")]
        if actual.get("cpu_quota") != requested["cpus"] * 100000 or actual.get("cpu_period") not in {0, 100000}:
            mismatches.append("CPU quota/period 与请求值不一致")
        if actual.get("memory_bytes") != requested["memory_mb"] * 1024 * 1024:
            mismatches.append("memory 与请求值不一致")
        # buildx docker-container driver 无公开 pids/swap driver-opt；明确记录为未施加，而非误报受限。
        if actual.get("memory_swap_bytes") not in {0, -1, None}:
            mismatches.append("检测到非默认 memory swap 配置，无法与计划的验证容器限制等价")
        if actual.get("pids_limit") not in {0, -1, None}:
            mismatches.append("检测到非默认 pids 配置，无法与计划的验证容器限制等价")
        return not mismatches, mismatches

    def create_task_builder(self, task: SingleImageTask) -> dict[str, Any]:
        if not task.builder_name:
            raise ConfigurationError("任务尚未准备 BuildKit builder 名称")
        requested = self.requested_resource_limits()
        probe = materialize_buildkit_runtime(buildkit_runtime_probe(self.confirmation.get("dependency_acquisition_plan"), task))
        buildkit_image = probe["selected"]["reference"]
        existing_code, existing_output = command_output(["docker", "buildx", "inspect", task.builder_name], timeout=30)
        lifecycle = "created"
        prior_actual = self.builder_actual_resources(task.builder_name) if existing_code == 0 else None
        matches, mismatches = self.builder_matches_requested_limits(prior_actual) if prior_actual else (False, ["builder 不存在"])
        rebuild_evidence = None
        if existing_code == 0 and matches:
            code, output = command_output(["docker", "buildx", "use", task.builder_name], timeout=30)
            lifecycle = "reused"
        else:
            if existing_code == 0:
                remove_code, remove_output = command_output(["docker", "buildx", "rm", "--force", task.builder_name], timeout=60)
                rebuild_evidence = {"reason": mismatches, "remove_returncode": remove_code, "remove_output": redact_text(remove_output[-1000:])}
                if remove_code != 0:
                    raise ConfigurationError("现有 BuildKit builder 参数不匹配且受控重建删除失败: {}".format(task.builder_name))
                lifecycle = "recreated"
            command = ["docker", "buildx", "create", "--name", task.builder_name, "--driver", "docker-container", "--driver-opt", "image={}".format(buildkit_image), "--driver-opt", "cpu-quota={}".format(requested["cpus"] * 100000), "--driver-opt", "memory={}m".format(requested["memory_mb"]), "--use"]
            code, output = command_output(command, timeout=60)
            # buildx create 可能因残留的同名 builder 报 "existing instance" 错误；
            # 此时先强制删除再重试创建，避免需要人工手动清理。
            if code != 0 and "existing instance" in output.lower():
                remove_code, remove_output = command_output(["docker", "buildx", "rm", "--force", task.builder_name], timeout=60)
                rebuild_evidence = rebuild_evidence or {}
                rebuild_evidence["stale_removal"] = {"returncode": remove_code, "output": redact_text(remove_output[-1000:])}
                if remove_code == 0:
                    code, output = command_output(command, timeout=60)
                    lifecycle = "recreated_after_stale"
        actual = self.builder_actual_resources(task.builder_name) if code == 0 else {"available": False, "reason": "builder 创建/复用失败，未执行 inspect"}
        actual_matches, actual_mismatches = self.builder_matches_requested_limits(actual)
        # docker-container driver 使用 lazy 启动：容器在首次构建时才创建，
        # 因此 builder 刚创建后可能无法通过 docker ps 找到容器来验收资源。
        # 此时信任 buildx create 传入的 driver-opt，标记为 lazy 启动待首次构建后验收。
        lazy_pending = code == 0 and not actual.get("available") and lifecycle in ("created", "recreated", "recreated_after_stale")
        if lazy_pending:
            actual_matches = True
            actual_mismatches = []
            actual["lazy_pending"] = True
            actual["note"] = "docker-container driver 懒启动：容器将在首次构建时自动创建；driver-opt 已传入 cpu-quota={} memory={}m".format(requested["cpus"] * 100000, requested["memory_mb"])
        evidence = {"builder": task.builder_name, "lifecycle": lifecycle, "requested_limits": requested, "buildkit_runtime": probe, "existing_inspect_returncode": existing_code, "existing_inspect_output": redact_text(existing_output[-1000:]), "prior_actual_resources": prior_actual, "rebuild": rebuild_evidence, "command": redact(command) if 'command' in locals() else ["docker", "buildx", "use", task.builder_name], "returncode": code, "output": redact_text(output[-2000:]), "actual_resources": actual, "requested_limits_matched": actual_matches, "mismatches": actual_mismatches, "limitations": ["BuildKit docker-container driver 当前仅由控制器配置并验收 CPU/内存；memory-swap 与 pids 不存在可移植的 buildx driver-opt，保留 Docker 实际值供审计。"]}
        atomic_json(self.task_dir(task) / BUILDKIT_BUILDER_SETUP_FILE, evidence)
        if code != 0 or not actual_matches:
            # 创建/验收失败后清理残留 builder，避免后续重试因同名 builder 残留而反复失败。
            remove_code, remove_output = command_output(["docker", "buildx", "rm", "--force", task.builder_name], timeout=60)
            evidence["cleanup_on_failure"] = {"returncode": remove_code, "output": redact_text(remove_output[-500:])}
            atomic_json(self.task_dir(task) / BUILDKIT_BUILDER_SETUP_FILE, evidence)
            raise ConfigurationError("无法创建或验收任务专属 BuildKit builder: {}".format(task.builder_name))
        return evidence

    def remove_task_builder(self, task: SingleImageTask) -> None:
        if task.builder_name:
            code, output = command_output(["docker", "buildx", "rm", "--force", task.builder_name], timeout=60)
            append_jsonl(self.run_dir / "logs" / "controller.log", {"event": "task_builder_removed", "task_id": task.task_id, "builder": task.builder_name, "returncode": code, "output_redacted": redact_text(output[-1000:]), "timestamp": time.time()})

    def task_dir(self, task: SingleImageTask) -> Path:
        return self.run_dir / "tasks" / task.task_id

    def task_dockerfiles_dir(self, task: SingleImageTask) -> Path:
        """任务 Dockerfile 归档目录，与单镜像的 dockerfiles/<project>/ 布局一致。"""
        return self.run_dir / "dockerfiles" / task.task_id

    def task_report_path(self, task: SingleImageTask) -> Path:
        return self.task_dir(task) / TASK_REPORT_DIR / TASK_REPORT_FILE_TEMPLATE.format(task.task_id)

    def build_net_ctx(self) -> dict[str, Any]:
        """返回确认记录中的构建容器网络上下文，未配置时返回默认桥接模式。"""
        return self.confirmation.get("build_net_ctx", {"build_net_mode": "bridge", "build_net_arg": "", "build_proxy": None, "build_no_proxy": None})

    def execution_plan(self, task: SingleImageTask) -> dict[str, Any]:
        """控制器将已确认的任务条件编译为 Worker 可直接执行的计划。"""
        if not task.builder_name:
            raise ConfigurationError("任务尚未准备 builder")
        dependencies = dependency_entries_for_task(self.confirmation.get("dependency_acquisition_plan", []), task)
        validation_resource_limits = self.requested_resource_limits()
        net_ctx = self.build_net_ctx()
        task_directory = self.task_dir(task)
        dockerfiles_dir = self.task_dockerfiles_dir(task)
        report_path = self.task_report_path(task)
        artifact_paths = {
            "dockerfiles_dir": str(dockerfiles_dir),
            "dockerfile_path": str(dockerfiles_dir / "Dockerfile.arm64"),
            "context_dockerfile_path": str(task_directory / "build_context" / "Dockerfile.arm64"),
            "original_dockerfile_backup_path": str(dockerfiles_dir / "Dockerfile.x86_orig"),
            "decision_table_path": str(dockerfiles_dir / "decision_table.md"),
            "analysis_dir": str(task_directory / "analysis"),
            "validation_dir": str(task_directory / "validation"),
            "build_context_dir": str(task_directory / "build_context"),
            "copied_build_context_dir": str(task_directory / "build_context"),
            "offline_resources_dir": str(task_directory / "build_context" / "offline_resources"),
            "report_path": str(report_path),
        }
        if task.migration_mode == "image_reconstruction":
            # 镜像重构模式以 build_context/ 为构建 context，其中含按需提取的离线资源。
            reconstruction_context = task_directory / "build_context"
            build_command = ["docker", "buildx", "build", "--builder", task.builder_name, "--platform", "linux/arm64", "--load", "--tag", task.target_image, "--file", str(artifact_paths["dockerfile_path"])]
            if net_ctx.get("build_net_arg"):
                build_command.append(net_ctx["build_net_arg"])
            build_proxy = net_ctx.get("build_proxy")
            if build_proxy:
                build_command.extend(["--build-arg", "HTTP_PROXY={}".format(build_proxy), "--build-arg", "HTTPS_PROXY={}".format(build_proxy)])
                if net_ctx.get("build_no_proxy"):
                    build_command.extend(["--build-arg", "NO_PROXY={}".format(net_ctx["build_no_proxy"])])
            build_command.append(str(reconstruction_context))
            return {"task_id": task.task_id, "migration_mode": task.migration_mode, "source_image": task.source_image, "target_image": task.target_image, "builder": task.builder_name, "build_context": str(reconstruction_context), "build_command": build_command, "artifact_paths": artifact_paths, "test_requirement": task.test_requirement, "dependency_acquisition_plan": dependencies, "validation_resource_limits": validation_resource_limits, "build_net_ctx": net_ctx, "worker_scope": "读取并遵守项目 Skill；执行已给定计划，不得重新执行全局预检、重新选择来源或突破本任务依赖白名单。"}
        if not task.build_context_workspace:
            raise ConfigurationError("任务尚未准备私有构建上下文")
        source_dockerfile = Path(task.build_context_workspace) / "Dockerfile"
        if not source_dockerfile.is_file():
            raise ConfigurationError("私有构建上下文缺少 Dockerfile: {}".format(source_dockerfile))
        dockerfile = Path(artifact_paths["dockerfile_path"])
        context_dockerfile = Path(artifact_paths["context_dockerfile_path"])
        if not context_dockerfile.is_file() or dockerfile.read_bytes() != context_dockerfile.read_bytes():
            shutil.copy2(dockerfile, context_dockerfile)
        build_command = ["docker", "buildx", "build", "--builder", task.builder_name, "--platform", "linux/arm64", "--load", "--tag", task.target_image, "--file", str(context_dockerfile)]
        # Dockerfile 作为命名工件保存在 dockerfiles/，构建前复制到私有 context 根目录给 BuildKit 使用。
        # 注入构建容器网络参数（详设 SKILL.md §5 构建容器网络与代理）
        if net_ctx.get("build_net_arg"):
            build_command.append(net_ctx["build_net_arg"])
        # 注入代理 build-arg；代理地址已在确认时经用户确认，此处直接传递给构建容器。
        build_proxy = net_ctx.get("build_proxy")
        if build_proxy:
            build_command.extend(["--build-arg", "HTTP_PROXY={}".format(build_proxy), "--build-arg", "HTTPS_PROXY={}".format(build_proxy)])
            build_no_proxy = net_ctx.get("build_no_proxy")
            if build_no_proxy:
                build_command.extend(["--build-arg", "NO_PROXY={}".format(build_no_proxy)])
        build_command.append(task.build_context_workspace)
        return {"task_id": task.task_id, "migration_mode": task.migration_mode, "source_image": task.source_image, "target_image": task.target_image, "builder": task.builder_name, "dockerfile": str(dockerfile), "artifact_paths": artifact_paths, "build_context": task.build_context_workspace, "build_command": build_command, "context_dockerfile": str(context_dockerfile), "test_requirement": task.test_requirement, "dependency_acquisition_plan": dependencies, "validation_resource_limits": validation_resource_limits, "build_net_ctx": net_ctx, "worker_scope": "读取并遵守项目 Skill；执行已给定计划，不得重新执行全局预检、重新选择来源或突破本任务依赖白名单。"}

    def render_prompt(self, task: SingleImageTask) -> Path:
        """将确认记录和执行计划渲染到单任务 Prompt 文本，输出到 tasks/<task_id>/agent-task-prompt.txt。"""
        if not PROMPT_TEMPLATE_PATH.is_file():
            raise ConfigurationError("单任务 Prompt 模板不存在: " + str(PROMPT_TEMPLATE_PATH))
        directory = self.task_dir(task)
        system_change_policy = "禁止执行 sudo、安装软件、修改 Docker daemon 或其他宿主机系统配置。"
        authorized_changes = self.confirmation.get("authorized_system_changes", [])
        if self.confirmation.get("system_change_authorized") is True and isinstance(authorized_changes, list) and authorized_changes:
            system_change_policy = "用户已明确授权本任务执行以下系统变更；仅可执行此清单中的命令，必须记录每条命令、影响和结果。未列出的 sudo、软件安装、Docker daemon 或其他宿主机配置修改仍然禁止。\n" + json.dumps(authorized_changes, ensure_ascii=False)
        port_policy = "固定宿主机端口：{}".format(", ".join(task.host_ports)) if task.host_ports else "动态端口：执行 docker run 时使用 -p 127.0.0.1::<容器端口>；容器启动成功后，必须通过 docker inspect 或 docker port 获取 Docker 实际分配的宿主机端口，并立即写入 task-execution-status.json 和 {}。".format(self.task_report_path(task))
        plan = self.execution_plan(task)
        plan_path = directory / TASK_EXECUTION_PLAN_FILE
        atomic_json(plan_path, plan)
        build_command_text = json.dumps(plan["build_command"], ensure_ascii=False) if plan.get("build_command") else "镜像重构模式无构建命令；按 Skill 使用 ai-migration 分析源镜像并重建 ARM64 镜像"
        # 支持用户在确认记录中注入自定义转换提示词片段（如额外的镜像站替换规则、Dockerfile 改造指导等）
        custom_injection = self.confirmation.get("custom_prompt_injection", "")
        if not isinstance(custom_injection, str):
            custom_injection = ""
        net_ctx_text = json.dumps(plan.get("build_net_ctx", {}), ensure_ascii=False)
        dockerfiles_dir = self.task_dockerfiles_dir(task)
        values = {"task_id": task.task_id, "source_image": task.source_image, "target_image": task.target_image, "migration_mode": task.migration_mode, "dockerfile_path": task.dockerfile_path or "未提供", "build_context": plan["build_context"], "collected_data_path": task.collected_data_path or "未提供", "task_dir": str(directory), "dockerfiles_dir": str(dockerfiles_dir), "dockerfile_output_path": str(dockerfiles_dir / "Dockerfile.arm64"), "context_dockerfile_path": str(directory / "build_context" / "Dockerfile.arm64"), "source_dockerfile_path": str(Path(task.build_context_workspace) / "Dockerfile") if task.build_context_workspace and (Path(task.build_context_workspace) / "Dockerfile").is_file() else task.dockerfile_path or "未提供", "original_dockerfile_backup_path": str(dockerfiles_dir / "Dockerfile.x86_orig"), "decision_table_path": str(dockerfiles_dir / "decision_table.md"), "analysis_dir": str(directory / "analysis"), "validation_dir": str(directory / "validation"), "build_context_dir": plan["build_context"], "copied_build_context_dir": str(directory / "build_context"), "offline_resources_dir": str(directory / "build_context" / "offline_resources"), "report_path": str(self.task_report_path(task)), "task_execution_status_path": str(directory / TASK_EXECUTION_STATUS_FILE), "external_service_retry_evidence_path": str(directory / EXTERNAL_SERVICE_RETRY_EVIDENCE_FILE), "execution_plan_path": str(plan_path), "build_command": build_command_text, "system_change_policy": system_change_policy, "network_policy": json.dumps(plan["dependency_acquisition_plan"], ensure_ascii=False), "builder_name": task.builder_name or "未提供", "validation_ports": port_policy, "validation_resource_limits": json.dumps(plan["validation_resource_limits"], ensure_ascii=False), "build_net_ctx": net_ctx_text, "custom_prompt_injection": custom_injection}
        try:
            rendered = string.Template(PROMPT_TEMPLATE_PATH.read_text(encoding="utf-8")).substitute(values)
        except (KeyError, ValueError) as exc:
            raise ConfigurationError("单任务 Prompt 模板格式非法: {}".format(exc)) from exc
        output = directory / AGENT_TASK_PROMPT_FILE
        output.write_text(rendered, encoding="utf-8")
        os.chmod(output, 0o600)  # Prompt 含构建命令和网络策略等敏感信息
        return output

    def record_task_resource_observation(self, task_id: str, resource: dict[str, Any], level: str, event: Optional[str] = None) -> None:
        """将运行期间可观察到的宿主机资源快照归属给当时运行的任务。"""
        minimum_fields = ("memory_available_mb", "swap_free_mb", "disk_free_mb", "inode_free")
        peak = self.task_resource_peaks.setdefault(task_id, {"samples": 0, "max_load_1m": None, "min_memory_available_mb": None, "min_swap_free_mb": None, "min_disk_free_mb": None, "min_inode_free": None, "last_level": None})
        peak["samples"] += 1
        peak["last_level"] = level
        load = resource.get("load_1m")
        if isinstance(load, (int, float)):
            peak["max_load_1m"] = load if peak["max_load_1m"] is None else max(peak["max_load_1m"], load)
        for field in minimum_fields:
            value = resource.get(field)
            if isinstance(value, (int, float)):
                target = "min_" + field
                peak[target] = value if peak[target] is None else min(peak[target], value)
        # 逐次资源采样已写入 metrics/resource-metrics.jsonl，任务事件只保留生命周期与水位变化，避免同一份数据存两处
        if event and event != "resource_sample":
            self.task_resource_events.setdefault(task_id, []).append({"event": event, "level": level, "timestamp": time.time()})

    def record_resource_event_for_running_tasks(self, event: str, level: str, resource: dict[str, Any]) -> None:
        for task_id in self.running:
            self.record_task_resource_observation(task_id, resource, level, event)

    def observe_task_containers(self, task: SingleImageTask) -> None:
        """持续采集任务 BuildKit 与带任务标签的验证容器峰值。"""
        candidates: dict[str, Optional[str]] = {"buildkit": self.builder_container_id(task.builder_name) if task.builder_name else None}
        code, output = command_output(["docker", "ps", "-q", "--filter", "label=image-migration.task_id={}".format(task.task_id)], timeout=15)
        candidates["validation"] = output.strip().splitlines()[0] if code == 0 and output.strip() else None
        for role, container_id in candidates.items():
            if not container_id:
                continue
            sample = docker_container_stats(container_id)
            peak = self.task_container_peaks.setdefault(task.task_id, {}).setdefault(role, {"container_id": container_id, "samples": 0, "max_memory_usage_mb": None, "max_cpu_percent": None, "max_pids": None, "unavailable_reasons": []})
            if not sample.get("available"):
                reason = sample.get("reason", "未知 docker stats 错误")
                if reason not in peak["unavailable_reasons"]:
                    peak["unavailable_reasons"].append(reason)
                continue
            peak["samples"] += 1
            for source, target in (("memory_usage_mb", "max_memory_usage_mb"), ("cpu_percent", "max_cpu_percent"), ("pids", "max_pids")):
                value = sample.get(source)
                if isinstance(value, (int, float)):
                    peak[target] = value if peak[target] is None else max(peak[target], value)

    def resource_budget_suggestion(self, task_id: str) -> dict[str, Any]:
        peaks = self.task_container_peaks.get(task_id, {})
        validation = peaks.get("validation", {})
        requested = self.requested_resource_limits()
        if not validation or validation.get("samples", 0) == 0:
            return {"available": False, "reason": "未采集到验证容器的 docker stats 样本，不能基于实测值建议预算", "requested": requested}
        memory_peak = validation.get("max_memory_usage_mb")
        pid_peak = validation.get("max_pids")
        cpu_peak = validation.get("max_cpu_percent")
        suggestion = {"available": True, "basis": "验证容器运行期 docker stats 峰值，内存/PID 向上取整并保留 25% 余量；CPU 按峰值百分比向上取整至核数", "requested": requested, "observed_peak": validation, "suggested": {}}
        if isinstance(memory_peak, (int, float)):
            suggestion["suggested"]["memory_mb"] = max(64, int(math.ceil(memory_peak * 1.25 / 64.0) * 64))
        if isinstance(pid_peak, (int, float)):
            suggestion["suggested"]["pids"] = max(16, int(math.ceil(pid_peak * 1.25 / 16.0) * 16))
        if isinstance(cpu_peak, (int, float)):
            suggestion["suggested"]["cpus"] = max(1, int(math.ceil(cpu_peak / 100.0)))
        return suggestion

    def sample_resources(self) -> str:
        resource = detect_resources(self.run_dir)
        pause_memory = int(self.scheduler.get("PAUSE_MEMORY_AVAILABLE_MB", DEFAULT_TASK_MEMORY_MB))
        pause_disk = int(self.scheduler.get("PAUSE_DISK_FREE_MB", DEFAULT_TASK_DISK_MB))
        hard_memory = int(self.scheduler.get("HARD_MEMORY_AVAILABLE_MB", 4096))
        hard_disk = int(self.scheduler.get("HARD_DISK_FREE_MB", 10240))
        if resource["memory_available_mb"] <= hard_memory or resource["disk_free_mb"] <= hard_disk:
            level = "hard"
        elif resource["memory_available_mb"] <= pause_memory or resource["disk_free_mb"] <= pause_disk:
            level = "pause"
        elif resource["load_1m"] is not None and resource["load_1m"] > resource["cpu"] * 0.9:
            level = "alert"
        else:
            level = "normal"
        self.record_resource_event_for_running_tasks("resource_sample", level, resource)
        for task_id in self.running:
            task = next(item for item in self.tasks if item.task_id == task_id)
            self.observe_task_containers(task)
        append_jsonl(self.run_dir / "metrics" / "resource-metrics.jsonl", {"timestamp": time.time(), "level": level, "resources": resource, "docker": docker_runtime_metrics(), "running": list(self.running), "container_peaks": self.task_container_peaks})
        return level

    def run(self) -> int:
        """控制器主循环：采样资源 → 回收已完成进程 → 补位新任务 → 保存状态，直到全部任务进入终态。\n        返回 0 全部成功，1 存在失败。"""
        timeout = int(self.scheduler.get("BUILD_TIMEOUT_MIN", 60)) * 60
        stall_timeout = int(self.scheduler.get("WORKER_STALL_TIMEOUT_MIN", 20)) * 60
        retry_limit = int(self.scheduler.get("MAX_RETRY", 3))
        recovery_samples = int(self.scheduler.get("RESOURCE_RECOVERY_SAMPLES", 3))
        normal_samples = 0
        try:
            while not all(task.state.terminal for task in self.tasks):
                level = self.sample_resources()
                if level == "hard":
                    self.record_resource_event_for_running_tasks("resource_hard_limit", level, detect_resources(self.run_dir))
                    self.cancel_over_budget_tasks()
                    self.paused = True
                    normal_samples = 0
                elif level in {"pause", "alert"}:
                    self.record_resource_event_for_running_tasks("resource_dispatch_paused", level, detect_resources(self.run_dir))
                    self.paused = True
                    normal_samples = 0
                else:
                    normal_samples += 1
                    if normal_samples >= recovery_samples:
                        self.paused = False
                self.reap(timeout, stall_timeout, retry_limit)
                if not self.paused:
                    self.promote_retries()
                    self.fill_slots(1 if normal_samples == recovery_samples else self.worker_limit)
                self.save_state()
                time.sleep(float(self.scheduler.get("POLL_INTERVAL_SEC", 2)))
        finally:
            # 清理所有残留 cgroup 目录，确保异常退出不泄漏
            cgroup_results = cgroup_cleanup_all(self.scheduler)
            if cgroup_results:
                append_jsonl(self.run_dir / "logs" / "controller.log", {"event": "cgroup_cleanup", "results": cgroup_results, "timestamp": time.time()})
            self.write_summary()
            if self.lock_file:
                fcntl.flock(self.lock_file.fileno(), fcntl.LOCK_UN)
                self.lock_file.close()
        return 0 if all(task.state == TaskState.SUCCESS for task in self.tasks) else 1

    def fill_slots(self, maximum_new: int) -> None:
        """为空闲 Worker 补位新任务：创建 builder、渲染 Prompt、submit Agent、记录句柄和 cgroup。\n        maximum_new 限制本次补位数，资源恢复时节流为 1。"""
        started = 0
        while len(self.running) < self.worker_limit and started < maximum_new:
            task = next((item for item in self.tasks if item.state == TaskState.PENDING), None)
            if not task:
                return
            task.attempts += 1; task.state = TaskState.RUNNING
            try:
                self.create_task_builder(task)
                prompt = self.render_prompt(task)
                handle = self.adapter.submit(task, prompt, self.task_dir(task), self.next_worker_id())
            except (ConfigurationError, OSError, ValueError) as exc:
                # 创建后验收失败时也回收本任务 builder，避免残留错误配置影响下一次恢复运行。
                self.remove_task_builder(task)
                task.state = TaskState.BLOCKED
                task.failure_reason = "TASK_SETUP_FAILED: {}".format(exc)
                task.intervention = {"problem": task.failure_reason, "evidence": {"builder_setup": str(self.task_dir(task) / BUILDKIT_BUILDER_SETUP_FILE)}, "diagnosis": {"classification": "TASK_SETUP_FAILED", "confidence": "observed", "explanation": "任务专属 BuildKit builder 或 Agent 启动失败，未启动迁移进程。"}, "manual_handoff": "请检查任务私有目录中的 BuildKit 设置记录和控制器日志，修复后使用 --resume 重新派发。", "options": ["修复后使用 --resume 重新派发（新 Agent 进程）", "使用 --intervention-policy skip 跳过", "取消任务", "终止本次运行"]}
                atomic_json(self.task_dir(task) / MANUAL_INTERVENTION_HANDOFF_FILE, task.intervention)
                atomic_json(self.task_dir(task) / TASK_FINAL_RESULT_FILE, task.to_dict())
                append_jsonl(self.run_dir / "logs" / "controller.log", {"event": "task_setup_failed", "task_id": task.task_id, "reason": task.failure_reason, "timestamp": time.time()})
                continue
            self.running[task.task_id] = handle
            self.task_resource_events.setdefault(task.task_id, []).append({"event": "task_started", "timestamp": time.time()})
            self.started[task.task_id] = self.progress_at[task.task_id] = time.time()
            handle_payload = handle.to_dict()
            if handle.pid:
                handle_payload["cgroup"] = cgroup_apply(handle.pid, self.task_dir(task), self.scheduler)
            atomic_json(self.task_dir(task) / AGENT_EXECUTION_HANDLE_FILE, handle_payload)
            atomic_json(self.task_dir(task) / TASK_EXECUTION_STATUS_FILE, {"task_id": task.task_id, "attempt": task.attempts, "state": "AGENT_STARTED", "updated_at": time.time(), "validation_port_strategy": "fixed" if task.host_ports else "docker_dynamic_at_container_start", "actual_host_ports": []})
            append_jsonl(self.run_dir / "logs" / "controller.log", {"event": "task_started", "task_id": task.task_id, "attempt": task.attempts, "handle": handle_payload, "timestamp": time.time()})
            started += 1

    def task_has_progress(self, task: SingleImageTask, handle: ExecutionHandle, previous: float) -> bool:
        """日志、阶段文件、Agent 运行记录任一变化即视为进展；BuildKit 与任务容器状态按指数退避探活。"""
        paths = [Path(path) for path in (handle.stdout_path, handle.stderr_path) if path]
        directory = self.task_dir(task)
        # OpenCode 会在长时间的 shell 命令结束后才刷新自身 JSON 事件流；真实 buildx 输出
        # 则会持续写入任务私有 logs/。将其纳入进展判定，避免正常的联网包安装被误判为无进展。
        paths.extend([directory / "stages", directory / "logs", directory / TASK_EXECUTION_STATUS_FILE])
        if any(latest_mtime(path) > previous for path in paths):
            # 文件已证明有进展，重置退避并顺延后端探活，避免高频调用 Docker 推高宿主负载。
            self.backend_probe_interval[task.task_id] = float(BACKEND_PROBE_BASE_SEC)
            self.backend_probe_at[task.task_id] = time.time() + BACKEND_PROBE_BASE_SEC
            return True
        now = time.time()
        if now < self.backend_probe_at.get(task.task_id, 0.0):
            return False
        buildkit_evidence = ""
        if task.builder_name:
            _, buildkit_evidence = command_output(["docker", "buildx", "inspect", task.builder_name], timeout=10)
        _, containers = command_output(["docker", "ps", "--filter", "label=image-migration.task_id={}".format(task.task_id), "--format", "{{.ID}} {{.Status}}"], timeout=10)
        fingerprint = "|".join((buildkit_evidence[-500:], containers[-500:]))
        previous_fingerprint = self.progress_fingerprints.get(task.task_id, "")
        self.progress_fingerprints[task.task_id] = fingerprint
        interval = self.backend_probe_interval.get(task.task_id, float(BACKEND_PROBE_BASE_SEC))
        self.backend_probe_interval[task.task_id] = min(interval * 2, float(BACKEND_PROBE_MAX_SEC))
        self.backend_probe_at[task.task_id] = now + interval
        return fingerprint != previous_fingerprint

    def reap(self, timeout: int, stall_timeout: int, retry_limit: int) -> None:
        """回收已退出/超时/停滞的 Worker 进程：收集工件、校验报告、诊断原因、finalize 任务。"""
        now = time.time()
        for task_id, handle in list(self.running.items()):
            task = next(item for item in self.tasks if item.task_id == task_id)
            exit_code = self.adapter.poll(handle)
            if exit_code is None and self.task_has_progress(task, handle, self.progress_at[task_id]):
                self.progress_at[task_id] = now
            if exit_code is None and now - self.started[task_id] > timeout:
                diagnosis = diagnose_execution(handle, "TASK_TIMEOUT", self.started[task_id], self.progress_at[task_id])
                diagnosis["termination"] = self.cancel_with_evidence(handle)
                self.finalize(task, handle, TaskState.TIMEOUT, "TIMEOUT", False, retry_limit, diagnosis); continue
            if exit_code is None and now - self.progress_at[task_id] > stall_timeout:
                diagnosis = diagnose_execution(handle, "STALL_TIMEOUT", self.started[task_id], self.progress_at[task_id])
                diagnosis["termination"] = self.cancel_with_evidence(handle)
                self.finalize(task, handle, TaskState.TIMEOUT, "STALLED", False, retry_limit, diagnosis); continue
            if exit_code is None:
                continue
            if exit_code == 0:
                try:
                    self.adapter.collect_artifacts(handle, self.task_dir(task))
                except (ConfigurationError, OSError, ValueError) as exc:
                    self.finalize(task, handle, TaskState.FAILED, "ARTIFACT_COLLECTION_FAILED: {}".format(exc), False, retry_limit)
                    continue
                if self.validate_report(task):
                    self.finalize(task, handle, TaskState.SUCCESS, None, False, retry_limit)
                    continue
                self.finalize(task, handle, TaskState.FAILED, "REPORT_INVALID", False, retry_limit)
            else:
                reason, retryable = classify_failure(exit_code, handle)
                self.finalize(task, handle, TaskState.FAILED, reason, retryable, retry_limit)

    def cancel_with_evidence(self, handle: ExecutionHandle) -> dict[str, Any]:
        """本地 CLI 使用可配置宽限期；远程后端保持其受控取消契约。"""
        if handle.pid:
            return terminate_process_group(handle, int(self.scheduler.get("TERMINATION_GRACE_SEC", 30)))
        return self.adapter.cancel(handle)

    def resource_attestation(self, task: SingleImageTask, handle: ExecutionHandle) -> dict[str, Any]:
        """汇总请求值、Docker 实际值、BuildKit 与 Agent cgroup 的可审计结论。"""
        requested = self.requested_resource_limits()
        setup_path = self.task_dir(task) / BUILDKIT_BUILDER_SETUP_FILE
        try:
            buildkit = json.loads(setup_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            buildkit = {"available": False, "reason": "未找到或无法解析 BuildKit 设置记录"}
        code, output = command_output(["docker", "ps", "-q", "--filter", "label=image-migration.task_id={}".format(task.task_id)], timeout=15)
        validation_id = output.strip().splitlines()[0] if code == 0 and output.strip() else None
        validation_actual = docker_inspect_host_config(validation_id) if validation_id else {"available": False, "reason": "未找到仍在运行的验证容器，无法在控制器侧验收 Docker HostConfig"}
        validation_check = {"available": validation_actual.get("available", False), "matched": False, "mismatches": []}
        if validation_actual.get("available"):
            expected_memory = requested["memory_mb"] * 1024 * 1024
            expected_swap = requested["memory_swap_mb"] * 1024 * 1024
            expected_cpu = requested["cpus"] * 100000
            checks = {"cpu_quota": validation_actual.get("cpu_quota") == expected_cpu, "memory_bytes": validation_actual.get("memory_bytes") == expected_memory, "memory_swap_bytes": validation_actual.get("memory_swap_bytes") == expected_swap, "pids_limit": validation_actual.get("pids_limit") == requested["pids"]}
            validation_check["matched"] = all(checks.values())
            validation_check["checks"] = checks
            validation_check["mismatches"] = [name for name, matched in checks.items() if not matched]
        else:
            validation_check["reason"] = validation_actual.get("reason")
        try:
            handle_payload = json.loads((self.task_dir(task) / AGENT_EXECUTION_HANDLE_FILE).read_text(encoding="utf-8"))
            agent_cgroup = handle_payload.get("cgroup", {"applied": False, "reason": "执行句柄没有 cgroup 记录"})
        except (OSError, json.JSONDecodeError):
            agent_cgroup = {"applied": False, "reason": "执行句柄不可读，无法确认 cgroup 状态"}
        # 会话 ID 在提交时尚未产生，不写入执行句柄；以 Agent 日志提取结果写入报告与汇总
        agent_session_id = handle.agent_session_id or extract_agent_session_id(handle)
        if agent_session_id:
            handle.agent_session_id = agent_session_id
        return {"requested": requested, "validation_container": {"actual": validation_actual, "verification": validation_check}, "buildkit": {"actual": buildkit.get("actual_resources"), "requested_limits_matched": buildkit.get("requested_limits_matched"), "mismatches": buildkit.get("mismatches", []), "limitations": buildkit.get("limitations", [])}, "agent_cgroup": agent_cgroup, "agent_session_id": agent_session_id, "container_runtime_peaks": self.task_container_peaks.get(task.task_id, {}), "host_runtime_peak": self.task_resource_peaks.get(task.task_id, {}), "budget_suggestion": self.resource_budget_suggestion(task.task_id)}

    def enrich_report_with_resource_attestation(self, task: SingleImageTask, handle: ExecutionHandle) -> None:
        report_path = self.task_report_path(task)
        try:
            report = json.loads(report_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        attestation = self.resource_attestation(task, handle)
        report["project"] = task.task_id
        report["resource_attestation"] = attestation
        # 在报告顶层也写入 agent_session_id，方便直接查阅
        if attestation.get("agent_session_id"):
            report["agent_session_id"] = attestation["agent_session_id"]
        atomic_json(report_path, report)

    def finalize(self, task: SingleImageTask, handle: ExecutionHandle, state: TaskState, reason: Optional[str], retryable: bool, retry_limit: int, diagnosis: Optional[dict[str, Any]] = None) -> None:
        """任务终态处理：回收 Worker、采集资源峰值、写入诊断和人工交接文件、决定重试/阻塞/跳过。"""
        self.running.pop(task.task_id, None); self.started.pop(task.task_id, None); self.progress_at.pop(task.task_id, None)
        self.backend_probe_at.pop(task.task_id, None); self.backend_probe_interval.pop(task.task_id, None)
        self.observe_task_containers(task)
        self.task_resource_events.setdefault(task.task_id, []).append({"event": "task_finalized", "state": state.value, "reason": reason, "timestamp": time.time()})
        self.enrich_report_with_resource_attestation(task, handle)
        self.remove_task_builder(task)
        cgroup_remove(self.task_dir(task), self.scheduler)  # 清理任务 cgroup 目录，防止资源泄漏
        if diagnosis:
            atomic_json(self.task_dir(task) / "task-termination-diagnosis-attempt-{}.json".format(task.attempts), diagnosis)
        task.failure_reason = reason
        if state != TaskState.SUCCESS and retryable and task.attempts <= retry_limit:
            task.state = TaskState.RETRY_WAIT
            task.retry_at = time.time() + retry_delay_sec(task.attempts, retry_evidence(self.task_dir(task), handle))
        elif state != TaskState.SUCCESS and self.intervention_policy == "retry" and task.attempts <= retry_limit:
            task.state = TaskState.RETRY_WAIT; task.retry_at = time.time()
        elif state != TaskState.SUCCESS and self.intervention_policy == "skip":
            task.state = TaskState.SKIPPED
        else:
            task.state = state if state == TaskState.SUCCESS or self.intervention_policy != "block" else TaskState.BLOCKED
            if task.state != TaskState.SUCCESS:
                task.intervention = {"problem": reason, "evidence": {"stdout": handle.stdout_path, "stderr": handle.stderr_path, "metrics": str(self.run_dir / "metrics" / "resource-metrics.jsonl"), "execution_handle": str(self.task_dir(task) / AGENT_EXECUTION_HANDLE_FILE)}, "diagnosis": diagnosis or {"classification": reason, "confidence": "observed", "explanation": "任务已进入终态，详见关联日志和工件。"}, "manual_handoff": "Worker 已终止或已退出；请在独立环境使用已保存的日志、任务工件和诊断记录人工尝试迁移。", "options": ["修复后使用 --resume 重新派发（新 Agent 进程）", "使用 --intervention-policy skip 跳过", "取消任务", "终止批次"]}
                atomic_json(self.task_dir(task) / MANUAL_INTERVENTION_HANDOFF_FILE, task.intervention)
        atomic_json(self.task_dir(task) / TASK_FINAL_RESULT_FILE, task.to_dict())
        append_jsonl(self.run_dir / "logs" / "controller.log", {"event": "task_finalized", "task_id": task.task_id, "state": task.state.value, "reason": reason, "timestamp": time.time()})

    def promote_retries(self) -> None:
        """将已到重试时间的 RETRY_WAIT 任务转为 PENDING，使其可被 fill_slots 补位。"""
        for task in self.tasks:
            if task.state == TaskState.RETRY_WAIT and task.retry_at <= time.time():
                task.state = TaskState.PENDING

    def cancel_over_budget_tasks(self) -> None:
        """资源硬上限触发时，取消所有运行中任务并写入诊断。"""
        for task_id, handle in list(self.running.items()):
            task = next(item for item in self.tasks if item.task_id == task_id)
            diagnosis = diagnose_execution(handle, "RESOURCE_HARD_LIMIT", self.started[task_id], self.progress_at[task_id])
            diagnosis["termination"] = self.cancel_with_evidence(handle)
            self.finalize(task, handle, TaskState.CANCELLED, "RESOURCE_HARD_LIMIT", False, 0, diagnosis)

    def validate_report(self, task: SingleImageTask) -> bool:
        """校验 build_reports/<task_id>.json：必须 SUCCESS、目标镜像一致、ARM64 架构、构建/启动/测试通过。\n        不以 Agent 自然语言回复作为成功依据。"""
        report_path = self.task_report_path(task)
        try:
            require_regular_file(report_path, "迁移报告")
            report = json.loads(report_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, ConfigurationError):
            return False
        # 报告字段统一使用 target_image / platform，与单镜像报告和任务定义对齐。
        if not (report.get("project") == task.task_id and report.get("status") == "SUCCESS" and report.get("target_image") == task.target_image and report.get("build_status") == "success" and report.get("startup_status") == "ok" and report.get("platform") == "linux/arm64" and report.get("test_status") in {"pass", "skip"}):
            return False
        if report.get("test_status") == "skip" and (not self.confirmation.get("allow_test_skip") or not report.get("notes")):
            return False
        if not task.host_ports:
            try:
                runtime_path = self.task_dir(task) / TASK_EXECUTION_STATUS_FILE
                require_regular_file(runtime_path, "任务执行状态")
                runtime = json.loads(runtime_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError, ConfigurationError):
                return False
            actual_ports = runtime.get("actual_host_ports")
            if not isinstance(actual_ports, list) or not actual_ports:
                return False
        allowed_roots = (str(self.task_dir(task).resolve()), str(self.task_dockerfiles_dir(task).resolve()))
        for field in ("dockerfile_path", "build_log_path", "startup_log_path"):
            if field not in report:
                continue
            try:
                resolved = str(Path(report[field]).resolve())
            except (TypeError, OSError):
                return False
            if not any(resolved == root or resolved.startswith(root + os.sep) for root in allowed_roots):
                return False
        return True

    def save_state(self) -> None:
        """原子写入 state.json，保存当前全部任务状态和运行中句柄，用于断点恢复。"""
        atomic_json(self.run_dir / "state.json", {"worker_limit": self.worker_limit, "paused": self.paused, "tasks": [task.to_dict() for task in self.tasks], "running": {task_id: handle.to_dict() for task_id, handle in self.running.items()}, "updated_at": time.time()})

    def write_summary(self) -> None:
        """全部任务终态后生成汇总：统计各状态数量、逐任务详情（含 agent_session_id 和资源观测）、失败归档信息。"""
        counters = {state.value: sum(task.state == state for task in self.tasks) for state in TaskState if state.terminal}
        projects = []
        for task in self.tasks:
            item = task.to_dict()
            # 从 agent-execution-handle.json 或任务级 build_reports/<task_id>.json 提取 agent session ID
            agent_session_id = None
            task_dir = self.task_dir(task)
            # 优先从任务级单项目报告读取（enrich_report_with_resource_attestation 已写入）
            try:
                report = json.loads((task_dir / "build_reports" / "{}.json".format(task.task_id)).read_text(encoding="utf-8"))
                agent_session_id = report.get("agent_session_id")
            except (OSError, json.JSONDecodeError):
                pass
            # 执行句柄不保存会话 ID；回退到从 Agent stdout 日志提取
            if not agent_session_id:
                try:
                    handle_payload = json.loads((task_dir / AGENT_EXECUTION_HANDLE_FILE).read_text(encoding="utf-8"))
                    stdout_path = handle_payload.get("stdout_path")
                    if stdout_path:
                        agent_session_id = extract_agent_session_id_from_log(stdout_path)
                except (OSError, json.JSONDecodeError):
                    pass
            if agent_session_id:
                item["agent_session_id"] = agent_session_id
            # 逐次资源采样见 sampling_series 指向的 metrics 文件，此处只保留生命周期与水位事件
            item["resource_observation"] = {
                "scope": "宿主机运行期间可观察的资源快照；容器峰值来自 docker stats，未采样到时会明确记录而不推断。",
                "peak": self.task_resource_peaks.get(task.task_id, {}),
                "container_peaks": self.task_container_peaks.get(task.task_id, {}),
                "budget_suggestion": self.resource_budget_suggestion(task.task_id),
                "events": self.task_resource_events.get(task.task_id, []),
                "sampling_series": str(self.run_dir / "metrics" / "resource-metrics.jsonl"),
            }
            # 失败/阻塞/取消/超时任务的归档信息：指向人工交接文件、日志和诊断
            if task.state != TaskState.SUCCESS and task.state.terminal:
                task_dir = self.task_dir(task)
                archive = {"manual_intervention_guide": str(task_dir / MANUAL_INTERVENTION_HANDOFF_FILE) if (task_dir / MANUAL_INTERVENTION_HANDOFF_FILE).is_file() else None, "task_final_result": str(task_dir / TASK_FINAL_RESULT_FILE) if (task_dir / TASK_FINAL_RESULT_FILE).is_file() else None, "logs": {"stdout": str(task_dir / "logs" / "agent-attempt-{}.stdout.log".format(task.attempts)), "stderr": str(task_dir / "logs" / "agent-attempt-{}.stderr.log".format(task.attempts))}, "validation_dir": str(task_dir / "validation") if (task_dir / "validation").is_dir() else None}
                item["archive"] = archive
            projects.append(item)
        summary_data = {"total": len(self.tasks), "states": counters, "projects": projects, "merged_duplicates": self.merged_duplicates, "timestamp": time.time()}
        (self.run_dir / "build_reports").mkdir(parents=True, exist_ok=True, mode=0o700)
        atomic_json(self.run_dir / "build_reports" / "summary.json", summary_data)
        self.write_summary_report_markdown(summary_data)

    def write_summary_report_markdown(self, summary_data: dict[str, Any]) -> None:
        """根据 summary.json 生成人类可读的批量迁移汇总 Markdown 报告。"""
        lines = ["# 批量镜像迁移汇总报告", ""]
        lines.append("## 总体统计")
        lines.append("")
        total = summary_data["total"]
        states = summary_data["states"]
        lines.append("| 指标 | 数量 |")
        lines.append("|------|------|")
        lines.append("| 总任务数 | {} |".format(total))
        if summary_data.get("merged_duplicates"):
            lines.append("| 已合并重复任务（不计入总数） | {} |".format(len(summary_data["merged_duplicates"])))
        for state_name, count in sorted(states.items()):
            lines.append("| {} | {} |".format(state_name, count))
        lines.append("")
        lines.append("## 逐任务详情")
        lines.append("")
        lines.append("| # | 任务ID | Agent Session | 源镜像 | 目标镜像 | 迁移方式 | 状态 | 尝试次数 | 失败原因 |")
        lines.append("|---|--------|--------------|--------|----------|----------|------|----------|----------|")
        for i, project in enumerate(summary_data["projects"], 1):
            task_id = project.get("task_id", "?")
            session = project.get("agent_session_id", "-") or "-"
            source = project.get("source_image", "?")
            target = project.get("target_image", "?")
            mode = project.get("migration_mode", "?")
            state = project.get("state", "?")
            attempts = project.get("attempts", 0)
            reason = project.get("failure_reason") or "-"
            lines.append("| {} | {} | {} | {} | {} | {} | {} | {} | {} |".format(i, task_id, session, source, target, mode, state, attempts, reason))
        lines.append("")
        # 失败任务归档信息
        failed_projects = [p for p in summary_data["projects"] if p.get("state") not in {"SUCCESS", None} and "archive" in p]
        if failed_projects:
            lines.append("## 失败任务归档")
            lines.append("")
            for project in failed_projects:
                archive = project["archive"]
                lines.append("### {}".format(project.get("task_id", "?")))
                lines.append("")
                if archive.get("manual_intervention_guide"):
                    lines.append("- 人工交接文件: `{}`".format(archive["manual_intervention_guide"]))
                if archive.get("task_final_result"):
                    lines.append("- 终态结果文件: `{}`".format(archive["task_final_result"]))
                if archive.get("logs"):
                    for log_type, log_path in archive["logs"].items():
                        lines.append("- {} 日志: `{}`".format(log_type, log_path))
                if archive.get("validation_dir"):
                    lines.append("- 构建与验证记录目录: `{}`".format(archive["validation_dir"]))
                lines.append("")
        lines.append("---")
        lines.append("报告生成时间: {}".format(time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(summary_data["timestamp"])) if summary_data.get("timestamp") else "N/A"))
        lines.append("")
        (self.run_dir / "build_reports" / "summary.md").write_text("\n".join(lines), encoding="utf-8")
        os.chmod(self.run_dir / "build_reports" / "summary.md", 0o600)


def ask_confirmation(question: str) -> bool:
    try:
        return input(question + " [yes/no]: ").strip().lower() in {"y", "yes"}
    except EOFError:
        return False


BATCH_CONFIG_DEFAULT_FILENAME = "config/batch-migration.yaml"
BATCH_SUMMARY_REPORT_TEMPLATE = Path(__file__).resolve().parents[1] / "templates" / "batch_migration_report_template.md"

# 配置文件必填节/字段定义：(JSON path, 是否必填, 描述)
CONFIG_REQUIRED_FIELDS = [
    ("scheduler", True, "调度参数节（WORKER_COUNT/BUILD_TIMEOUT_MIN 等）"),
    ("agent", True, "Agent 配置节（default_type/adapters）"),
    ("agent.default_type", True, "默认 Agent 类型（agent.adapters 中的键名）；"),
    ("agent.adapters", True, "Agent 适配器配置"),
]


def validate_config(config: dict[str, Any]) -> list[str]:
    """校验批量迁移配置文件结构完整性；返回缺失项描述列表（空=全部通过）。"""
    missing = []
    for path, required, description in CONFIG_REQUIRED_FIELDS:
        if not required:
            continue
        parts = path.split(".")
        obj = config
        found = True
        for part in parts:
            if not isinstance(obj, dict) or part not in obj:
                found = False
                break
            obj = obj[part]
        if not found:
            missing.append("{}.{}".format(path, description) if description else path)
    # 通用结构检查：agent.adapters 必须是对象；具体工具的必填项由选中 Adapter 自行校验
    agent = config.get("agent")
    adapters = agent.get("adapters") if isinstance(agent, dict) else None
    if adapters is not None and not isinstance(adapters, dict):
        missing.append("agent.adapters: 必须为对象（键名即 Agent 类型）")
    return missing


def main() -> int:
    parser = argparse.ArgumentParser(description="Docker 镜像批量迁移控制器")
    parser.add_argument("--tasks", type=Path, help="仅接受业务 Agent 生成并经用户确认的 candidate-tasks.json")
    parser.add_argument("--config", type=Path, help="批量迁移配置文件路径；默认读取 <run-dir>/config/batch-migration.yaml")
    parser.add_argument("--confirmation", type=Path, help="业务 Agent 写入的 batch-confirmation.json")
    parser.add_argument("--prepare-intake", action="store_true", help="生成业务 Agent 的任务导入 Prompt 后退出")
    parser.add_argument("--preflight-only", action="store_true", help="根据 candidate-tasks.json 生成统一前置门禁计划，供用户确认")
    parser.add_argument("--run-dir", type=Path, required=True, help="运行目录；由 Skill 按 arm_builds_<YYYYMMDD> 命名后传入")
    parser.add_argument("--agent-type", help="Agent 类型（agent.adapters 中的键名）；合法性由配置与实现加载判断")
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--intervention-policy", choices=["block", "retry", "skip"], default="block")
    parser.add_argument("--yes", action="store_true", help="仅在上层已完成用户确认时使用")
    args = parser.parse_args()
    try:
        # --prepare-intake 阶段：自动生成默认配置（如不存在）+ 渲染 intake prompt
        if args.prepare_intake:
            generated_config = generate_default_config(args.run_dir)
            config_path = args.config or generated_config
            load_data(config_path)
            print(render_intake_prompt(args.run_dir))
            return 0
        # --config 默认从 run-dir/config/batch-migration.yaml 读取
        config_path = args.config or (args.run_dir / BATCH_CONFIG_DEFAULT_FILENAME)
        if not args.tasks:
            raise ConfigurationError("必须指定由业务 Agent 生成的 --tasks，或先使用 --prepare-intake")
        raw_tasks = load_data(args.tasks)
        if not isinstance(raw_tasks, list) or not raw_tasks:
            raise ConfigurationError("tasks 必须是非空 JSON/YAML 数组")
        tasks = [SingleImageTask.from_dict(raw) for raw in raw_tasks]
        prior_preflight_path = args.run_dir / "batch-preflight-plan.json"
        if not args.preflight_only and prior_preflight_path.is_file():
            prior_plan = load_data(prior_preflight_path)
            plan_entries = prior_plan.get("dependency_acquisition_plan") if isinstance(prior_plan, dict) else None
            if plan_entries is not None:
                expected_plan = {
                    "dependency_acquisition_plan": plan_entries,
                    "dependency_plan_fingerprint": dependency_plan_fingerprint(plan_entries),
                }
            else:
                expected_plan = build_expected_dependency_plan(tasks)
        else:
            expected_plan = build_expected_dependency_plan(tasks)
        config = load_data(config_path)
        # 快速失败：校验配置文件必填项
        config_missing = validate_config(config)
        if config_missing:
            raise ConfigurationError("配置文件缺少必填项: " + "; ".join(config_missing))
        if args.preflight_only:
            # 预检阶段尚无确认记录：显式参数必须校验；默认工具仅在配置中存在时校验，
            # 避免尚未完成工具确认的第三方配置被默认值误拦截（运行阶段仍会再次校验选中项）
            configured_adapters = config.get("agent", {}).get("adapters", {})
            preflight_selected = args.agent_type or config.get("agent", {}).get("default_type", "opencode")
            if args.agent_type or (isinstance(configured_adapters, dict) and preflight_selected in configured_adapters):
                validate_adapter_config(config, preflight_selected)
            args.run_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            plan = build_batch_preflight_plan(tasks, config, args.run_dir, expected_plan["dependency_acquisition_plan"])
            plan["dependency_plan_fingerprint"] = expected_plan["dependency_plan_fingerprint"]
            atomic_json(args.run_dir / "batch-preflight-plan.json", plan)
            print(args.run_dir / "batch-preflight-plan.json")
            return 0 if plan["ready_for_confirmation"] else 2
        confirmation_path = args.confirmation or args.run_dir / "input" / "batch-confirmation.json"
        confirmation = load_confirmation(confirmation_path, expected_plan)
        scheduler = config.setdefault("scheduler", {})
        for key in ("BUILD_TIMEOUT_MIN", "WORKER_STALL_TIMEOUT_MIN", "MAX_RETRY", "WORKER_COUNT"):
            scheduler[key] = confirmation[key]
        intervention_policy = confirmation.get("intervention_policy", args.intervention_policy)
        if intervention_policy not in {"block", "retry", "skip"}:
            raise ConfigurationError("确认记录中的 intervention_policy 非法")
        # 主 Agent 在调用脚本前已完成执行策略决策（优先级 1-4），确保有可用 CLI 才会调用本脚本
        explicit_type = args.agent_type
        confirmed_type = confirmation.get("agent_preference")
        if explicit_type and confirmed_type and explicit_type != confirmed_type:
            raise ConfigurationError("显式 --agent-type={} 与确认记录 agent_preference={} 不一致；请重新确认后再执行".format(explicit_type, confirmed_type))
        selected = explicit_type or confirmed_type or config.get("agent", {}).get("default_type", "opencode")
        adapter = build_adapter(config, selected)
        # 防御性校验：主 Agent 已确认有可用 CLI，此处再次验证；若不可用则快速失败而非静默进入错误状态
        check = adapter.validate_environment()
        if not check.available:
            raise ConfigurationError("Agent CLI {} 环境不可用: {}；主 Agent 应在调用脚本前确保 CLI 可用".format(selected, check.evidence))
        controller = BatchMigrationController(tasks, config, args.run_dir, adapter, not args.yes, intervention_policy, args.resume, confirmation)
        controller.initialize()
        return controller.run()
    except ConfigurationError as exc:
        print("批量迁移未启动: {}".format(exc), file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("用户取消", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
