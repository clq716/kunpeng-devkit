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
RETRYABLE_PATTERNS = ("connection reset", "connection timed out", "timeout")  # 可重试的网络错误特征（纯文本子串）
RETRYABLE_HTTP_STATUS_PATTERN = re.compile(r"(?<![0-9a-z])(?:408|429|500|502|503|504)(?![0-9a-z])")  # 独立出现的可重试 HTTP 状态码，避免命中端口/字节数（如 15000、500MB）
REGISTRY_AUTH_EVIDENCE_PATTERN = re.compile(r"unauthorized|forbidden|access denied|denied:\s*requested access|authentication required|(?<![0-9a-z])401(?![0-9a-z])|(?<![0-9a-z])403(?![0-9a-z])")  # 认证失败特征；词级匹配，避免本地 "permission denied" 或普通数字误判为 Registry 认证失败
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
    dependency_acquisition_plan: Optional[Any] = None
    state: TaskState = TaskState.PENDING
    attempts: int = 0
    failure_reason: Optional[str] = None
    intervention: Optional[dict[str, Any]] = None
    retry_at: float = 0.0
    validation_ports: list[str] = dataclasses.field(default_factory=list)
    build_context_workspace: Optional[str] = None
    builder_name: Optional[str] = None
    execution_outcome: Optional[str] = None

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
        if raw.get("source") is not None and raw["source"] not in {"local", "remote"}:
            raise ConfigurationError("source 必须是 local 或 remote")
        if raw.get("dependency_acquisition_plan") is not None:
            if not isinstance(raw["dependency_acquisition_plan"], (list, dict)):
                raise ConfigurationError("任务 dependency_acquisition_plan 必须是数组或 dependencies 对象")
            dependency_entries(raw["dependency_acquisition_plan"])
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
        if result.get("dependency_acquisition_plan") is None:
            result.pop("dependency_acquisition_plan", None)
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


def _reject_json_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """JSON 对象构造钩子：出现重复键时报错，避免后值静默覆盖前值。"""
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("JSON 对象存在重复键: " + str(key))
        result[key] = value
    return result


def _build_strict_yaml_loader():
    """构造拒绝重复键的 SafeLoader：同一映射中重复键直接报错。

    YAML 规范本身不禁止重复键，PyYAML 默认静默取后者；配置文件中重复键
    几乎总是填充位置错误的信号（例如在 preflight 下新增了第二个
    test_requirements 键），必须在加载期暴露而不是静默忽略。
    """
    import yaml

    class StrictSafeLoader(yaml.SafeLoader):
        def construct_mapping(self, node, deep=False):
            seen = set()
            for key_node, _value_node in node.value:
                key = self.construct_object(key_node, deep=deep)
                try:
                    hash(key)
                except TypeError as exc:
                    raise yaml.constructor.ConstructorError(
                        "while constructing a mapping", node.start_mark,
                        "found unhashable key", key_node.start_mark) from exc
                if key in seen:
                    raise yaml.constructor.ConstructorError(
                        "while constructing a mapping", node.start_mark,
                        "found duplicate key ({})".format(key), key_node.start_mark)
                seen.add(key)
            return super().construct_mapping(node, deep)

    return StrictSafeLoader


def load_data(path: Path) -> Any:
    """读取 JSON 或 YAML 输入文件，校验为普通文件、UTF-8、非符号链接、无重复键。"""
    require_regular_file(path, "输入文件")
    try:
        content = path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise ConfigurationError("输入文件必须是 UTF-8 文本") from exc
    if path.suffix.lower() == ".json":
        try:
            return json.loads(content, object_pairs_hook=_reject_json_duplicate_keys)
        except ValueError as exc:
            raise ConfigurationError("{}: {}".format(redact_text(str(path)), redact_text(str(exc)))) from exc
    try:
        import yaml  # type: ignore  # noqa: F401
    except ImportError as exc:
        raise ConfigurationError("YAML 配置需要 PyYAML：pip install pyyaml") from exc
    try:
        return yaml.load(content, Loader=_build_strict_yaml_loader()) or {}
    except yaml.YAMLError as exc:
        text = str(exc)
        lines = text.splitlines()
        # 优先提取重复键等关键诊断行，避免只取首行（"while constructing a mapping"）丢失原因
        summary = next((line for line in lines if "duplicate key" in line), None) or (lines[0] if lines else text)
        raise ConfigurationError("{}: {}".format(redact_text(str(path)), redact_text(summary))) from exc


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
    avail_mb = resources["memory_available_mb"]
    # 根据机器规格联合渲染并发与单任务预算，保证推荐值能通过 calculate_safe_workers 的安全上限校验
    # （预留 20% CPU 和 25% 内存给宿主/Docker/BuildKit；每任务内存保底 2048MB，不足时降并发）。
    reserved_cpu = max(2, math.ceil(cpu * 0.20))
    workers = max(1, min(3, (cpu - reserved_cpu) // 3))
    reserved_mem = max(4096, math.ceil(mem_mb * 0.25))
    usable_mem = max(0, avail_mb - reserved_mem)
    while workers > 1 and usable_mem // workers < 2048:
        workers -= 1
    task_cpu = max(2, (cpu - reserved_cpu) // workers)
    # 每任务内存取每 worker 份额的 75%，为可用内存的正常波动留余量，避免推荐值卡在校验边界上。
    task_mem = min(8192, max(2048, (usable_mem // workers) * 3 // 4))
    values = {
        "WORKER_COUNT": str(workers),
        "TASK_CPU_LIMIT": str(task_cpu),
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


def candidate_dependency_entries(tasks: list[SingleImageTask]) -> list[dict[str, Any]]:
    """保留任务内显式依赖计划；未写归属的项仅属于该任务。"""
    entries: list[dict[str, Any]] = []
    for task in tasks:
        if task.dependency_acquisition_plan is None:
            continue
        for raw in dependency_entries(task.dependency_acquisition_plan):
            entry = dict(raw)
            entry.setdefault("task_id", task.task_id)
            if entry["task_id"] not in {task.task_id, "shared"}:
                raise ConfigurationError("候选任务依赖只能归属本任务或 shared")
            if entry not in entries:
                entries.append(entry)
    return entries


def candidate_dependency_plan_fingerprint(tasks: list[SingleImageTask]) -> str:
    return dependency_plan_fingerprint({task.task_id: task.dependency_acquisition_plan for task in tasks if task.dependency_acquisition_plan is not None})


def check_candidate_dependency_entries(tasks: list[SingleImageTask], plan: Any) -> None:
    entries = dependency_entries(plan)
    if any(entry not in entries for entry in candidate_dependency_entries(tasks)):
        raise ConfigurationError("候选任务的显式依赖计划与预检计划不一致；请重新执行 --preflight-only")


def derive_default_dependency_plan(
    tasks: list[SingleImageTask],
    existing_plan: Optional[Any] = None,
    *,
    default_source: str = "remote",
    buildkit_image: str = DEFAULT_BUILDKIT_IMAGE,
) -> list[dict[str, Any]]:
    """仅为未提供显式计划的任务推导依赖，不为本地任务隐式添加远程来源。"""
    if default_source not in {"local", "remote"}:
        raise ConfigurationError("default_source 必须是 local 或 remote")
    entries: list[dict[str, Any]] = [dict(item) for item in dependency_entries(existing_plan)] if existing_plan is not None else []
    for entry in candidate_dependency_entries(tasks):
        if entry not in entries:
            entries.append(entry)
    for task in tasks:
        if task.dependency_acquisition_plan is not None:
            continue
        source_entry = next((item for item in entries if item.get("dependency") == "source_image" and item.get("task_id") == task.task_id), None)
        task_source = task.source or (source_entry.get("source") if source_entry else None) or default_source
        if task_source not in {"local", "remote"}:
            raise ConfigurationError("任务依赖来源必须是 local 或 remote")
        if not any(item.get("dependency") == "buildkit_runtime" and item.get("task_id", "shared") in {task.task_id, "shared"} for item in entries):
            entries.append({"dependency": "buildkit_runtime", "task_id": task.task_id, "source": task_source, "reference": buildkit_image})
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


def build_expected_dependency_plan(tasks: list[SingleImageTask], existing_plan: Optional[Any] = None, *, default_source: str = "remote") -> dict[str, Any]:
    """显式确认计划优先；否则保留候选计划并仅推导未提供计划的任务。"""
    if existing_plan is not None:
        if not isinstance(existing_plan, (list, dict)):
            raise ConfigurationError("dependency_acquisition_plan 必须是数组或 dependencies 对象")
        check_candidate_dependency_entries(tasks, existing_plan)
        plan = existing_plan
    else:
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
    reject_proxy_values(confirmation)
    return confirmation


def reject_proxy_values(value: Any) -> None:
    """不接收代理值，避免把可能包含凭据的代理写入命令、Prompt 或快照。"""
    if isinstance(value, dict):
        for key, item in value.items():
            if "proxy" in str(key).lower() and item not in (None, "", False, [], {}):
                raise ConfigurationError("暂不支持在确认记录中配置代理值；请移除代理配置并重新预检")
            reject_proxy_values(item)
    elif isinstance(value, list):
        for item in value:
            reject_proxy_values(item)


def snapshot_safe(value: Any) -> Any:
    """快照中不保存代理、认证值或带用户信息的 URL。"""
    if isinstance(value, dict):
        sensitive = re.compile(r"(?i)(proxy|password|passwd|token|secret|credential|authorization|api[_-]?key|auth[_-]?key)")
        safe_fields = {"auth_method", "auth_required", "auth_configured", "authentication_method", "authentication_required", "authentication_configured"}
        return {key: ("<redacted>" if item and str(key) not in safe_fields and sensitive.search(str(key)) else snapshot_safe(item)) for key, item in value.items()}
    if isinstance(value, list):
        return [snapshot_safe(item) for item in value]
    if isinstance(value, str):
        value = re.sub(r"(?i)\b((?:https?|all|no)_proxy)\s*[=:]\s*[^\s,;]+", r"\1=<redacted>", value)
        value = re.sub(r"(?i)([a-z][a-z0-9+.-]*://)[^/@\s]+@", r"\1<redacted>@", value)
        return redact_text(value)
    return value


def configured_network_modes(config: dict[str, Any]) -> dict[str, str]:
    settings = config.get("preflight", {})
    if not isinstance(settings, dict):
        raise ConfigurationError("preflight 必须是对象")
    modes = settings.get("network_modes", {})
    if not isinstance(modes, dict) or any(name not in {"build", "test"} or not isinstance(mode, str) or mode not in {"bridge", "host", "none"} for name, mode in modes.items()):
        raise ConfigurationError("preflight.network_modes 只接受 build/test 的 bridge、host 或 none")
    return {name: modes.get(name, "bridge") for name in ("build", "test")}


def validate_network_confirmation(config: dict[str, Any], confirmation: dict[str, Any], prior_preflight: Optional[dict[str, Any]] = None) -> dict[str, str]:
    """确认、已展示预检和当前配置必须一致；host 须单独明确授权。"""
    reject_proxy_values(confirmation)
    modes = configured_network_modes(config)
    confirmed = confirmation.get("network_modes")
    if confirmed is not None and confirmed != modes:
        raise ConfigurationError("确认记录的 network_modes 与预检配置不一致，请重新预检并确认")
    if "host" in modes.values() and (confirmed != modes or confirmation.get("host_network_authorized") is not True):
        raise ConfigurationError("host 网络需要在确认记录中明确授权 host_network_authorized=true 并确认 build/test 模式")
    if prior_preflight is not None and prior_preflight.get("network_modes") != modes:
        raise ConfigurationError("当前 network_modes 与已展示预检计划不一致，请重新执行 --preflight-only")
    net_ctx = confirmation.get("build_net_ctx", {})
    allowed = {"build_net_mode", "build_net_arg", "build_proxy", "build_no_proxy", "probe_evidence"}
    if not isinstance(net_ctx, dict) or not set(net_ctx).issubset(allowed):
        raise ConfigurationError("build_net_ctx 格式非法或包含不支持的字段")
    if "build_net_mode" in net_ctx and net_ctx["build_net_mode"] != modes["build"]:
        raise ConfigurationError("build_net_ctx.build_net_mode 与预检 build 网络模式不一致")
    expected_arg = {"bridge": {"", "--network=default"}, "host": {"--network=host"}, "none": {"--network=none"}}[modes["build"]]
    if "build_net_arg" in net_ctx and net_ctx["build_net_arg"] not in expected_arg:
        raise ConfigurationError("build_net_ctx.build_net_arg 与预检 build 网络模式不一致")
    return modes


def atomic_write(path: Path, text: str) -> None:
    """原子写入文本文件：先写临时文件再 os.replace，避免并发读写看到不完整内容。"""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.exists() and path.is_symlink():
        raise ConfigurationError("拒绝覆盖符号链接文件: " + redact_text(str(path)))
    try:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, prefix=".tmp-", delete=False) as stream:
            temporary = Path(stream.name)
            os.chmod(temporary, 0o600)
            stream.write(text)
        os.replace(temporary, path)
    finally:
        if "temporary" in locals() and temporary.exists():
            temporary.unlink()


def atomic_json(path: Path, payload: Any) -> None:
    """原子写入 JSON 文件：先写临时文件再 os.replace，避免并发读写看到不完整内容。"""
    atomic_write(path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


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


_DOCKER_DATA_ROOT_CACHE: list = []


def docker_data_root() -> Optional[str]:
    """查询 Docker daemon 数据根目录（daemon 生命周期内不变，缓存结果）；不可用时返回 None。"""
    if not _DOCKER_DATA_ROOT_CACHE:
        code, output = command_output(["docker", "info", "--format", "{{.DockerRootDir}}"], timeout=15)
        root = output.strip() if code == 0 and output.strip().startswith("/") else None
        _DOCKER_DATA_ROOT_CACHE.append(root)
    return _DOCKER_DATA_ROOT_CACHE[0]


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
    disk_free_mb = usage.free // 1024 // 1024
    # 磁盘预算必须覆盖 Docker daemon 实际数据根：镜像层与 BuildKit 缓存写入 daemon 存储，
    # 与运行目录可能不在同一文件系统（例如运行目录位于 tmpfs）。按各路径最低值计算预算，
    # 并保留逐路径明细供预检计划展示与阻塞归因。
    disk_paths: dict[str, Any] = {str(work_dir): {"disk_free_mb": disk_free_mb, "inode_free": inode_free}}
    docker_root = docker_data_root()
    if docker_root:
        try:
            root_usage = shutil.disk_usage(docker_root)
            root_inode = None
            try:
                root_inode = os.statvfs(docker_root).f_favail
            except OSError:
                pass
            disk_paths[docker_root] = {"disk_free_mb": root_usage.free // 1024 // 1024, "inode_free": root_inode}
        except (OSError, ValueError):
            pass
    for path_info in disk_paths.values():
        if path_info["disk_free_mb"] is not None:
            disk_free_mb = min(disk_free_mb, path_info["disk_free_mb"])
        if path_info["inode_free"] is not None:
            inode_free = path_info["inode_free"] if inode_free is None else min(inode_free, path_info["inode_free"])
    return {"cpu": cpu, "memory_total_mb": memory_total, "memory_available_mb": memory_available, "swap_free_mb": swap_free, "disk_free_mb": disk_free_mb, "inode_free": inode_free, "disk_paths": disk_paths, "load_1m": os.getloadavg()[0] if hasattr(os, "getloadavg") else None}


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


def extract_agent_session_id_from_log(stdout_path: Optional[str]) -> Optional[str]:
    """从给定路径的 Agent stdout JSONL 日志中提取第一个 sessionID。

    OpenCode 等 CLI 以 JSONL 事件流输出到 stdout，每条事件包含
    ``"sessionID":"ses_xxx"``。控制器在任务启动后短暂延迟或任务结束时
    调用此函数提取，保证 Worker 报告和汇总报告可追溯 Agent 会话。
    仅扫描文件头部；sessionID 通常出现在前几条事件中，
    超过 200 行后停止，避免大文件全量遍历影响控制器性能。
    """
    if not stdout_path or not Path(stdout_path).is_file():
        return None
    try:
        with open(stdout_path, "r", encoding="utf-8", errors="replace") as f:
            for i, line in enumerate(f):
                if len(line) > 1_000_000:  # 防御异常长行
                    continue
                match = _SESSION_ID_PATTERN.search(line)
                if match:
                    return match.group(1)
                if i > 200:
                    break
    except OSError:
        pass
    return None


def extract_agent_session_id(handle: ExecutionHandle) -> Optional[str]:
    """从 Agent 运行句柄的 stdout 日志中提取 session ID。"""
    return extract_agent_session_id_from_log(handle.stdout_path)


def _docker_failure_status(output: str, default: str) -> str:
    """区分缺少命令、daemon/权限故障和镜像或网络故障。"""
    text = output.lower()
    if any(part in text for part in ("no such file or directory: 'docker'", 'no such file or directory: "docker"', "docker: command not found", "executable file not found")):
        return "TOOL_MISSING"
    if "permission denied" in text:
        return "DOCKER_PERMISSION_DENIED"
    if any(part in text for part in ("cannot connect to the docker daemon", "is the docker daemon running", "error during connect")):
        return "DOCKER_DAEMON_UNAVAILABLE"
    return default


def docker_preflight() -> dict[str, Any]:
    """只读检查 Docker/Buildx；缺少工具时不伪装成网络失败。"""
    checks: dict[str, Any] = {}
    commands = {"docker_cli": ["docker", "--version"], "docker_daemon": ["docker", "info", "--format", "{{.ServerVersion}}"], "buildx": ["docker", "buildx", "version"], "buildx_builder_list": ["docker", "buildx", "ls"]}
    for name, command in commands.items():
        if name != "docker_cli" and checks["docker_cli"].get("status") == "TOOL_MISSING":
            checks[name] = {"ok": False, "status": "TOOL_MISSING", "evidence": "Docker CLI 不可用，未执行此检查"}
            continue
        if name == "buildx_builder_list" and checks["buildx"].get("status") == "TOOL_MISSING":
            checks[name] = {"ok": False, "status": "TOOL_MISSING", "evidence": "Buildx 不可用，未执行此检查"}
            continue
        code, output = command_output(command)
        text = output.lower()
        missing_buildx = name.startswith("buildx") and code != 0 and (
            "'buildx' is not a docker command" in text or '"buildx" is not a docker command' in text
            or ('unknown command' in text and 'buildx' in text)
        )
        status = "OK" if code == 0 else "TOOL_MISSING" if missing_buildx else _docker_failure_status(output, "DOCKER_CHECK_FAILED")
        checks[name] = {"ok": code == 0, "status": status, "evidence": redact_text(output[:1000])}
    if checks["docker_cli"].get("status") == "TOOL_MISSING" or checks["buildx"].get("status") == "TOOL_MISSING":
        checks["arm64_build_capability"] = {"ok": False, "status": "TOOL_MISSING", "evidence": "Docker CLI 或 Buildx 不可用，未检查 ARM64 构建能力", "platforms": ""}
        return checks
    # 不 bootstrap builder：此操作可能启动或拉取 BuildKit 组件。
    code, output = command_output(["docker", "buildx", "inspect"], timeout=60)
    platform_match = re.search(r"Platforms:\s*(.+)", output)
    platforms = platform_match.group(1) if platform_match else ""
    ok = code == 0 and "linux/arm64" in platforms
    checks["arm64_build_capability"] = {"ok": ok, "status": "OK" if ok else _docker_failure_status(output, "ARM64_CAPABILITY_UNAVAILABLE"), "evidence": redact_text(output[:1000]), "platforms": platforms}
    return checks


def _network_endpoint_parts(endpoint: Any) -> tuple[str, int, str]:
    """解析 URL、主机端口或 IPv6；返回不含路径、查询参数及凭据的端点。"""
    import ipaddress
    from urllib.parse import urlsplit

    if not isinstance(endpoint, str) or not endpoint or endpoint != endpoint.strip() or any(char.isspace() or ord(char) < 32 for char in endpoint) or len(endpoint) > 2048:
        raise ValueError("端点必须是非空、无空白的单行字符串")
    scheme = ""
    try:
        if "://" in endpoint:
            parsed = urlsplit(endpoint)
            scheme = parsed.scheme.lower()
            if not re.fullmatch(r"[a-z][a-z0-9+.-]*", scheme) or not parsed.netloc or parsed.netloc.endswith(":") or parsed.username is not None or parsed.password is not None:
                raise ValueError("URL 不能包含用户信息，且必须包含主机和有效端口")
            host, port = parsed.hostname, parsed.port
        else:
            if any(char in endpoint for char in "/?#@"):
                raise ValueError("主机端点不能包含路径、查询参数或用户信息")
            try:
                address = ipaddress.ip_address(endpoint)
            except ValueError:
                parsed = urlsplit("//" + endpoint)
                host, port = parsed.hostname, parsed.port
                if parsed.path or parsed.netloc.endswith(":") or parsed.username is not None or parsed.password is not None:
                    raise ValueError("非法主机端点")
            else:
                host, port = str(address), None
        if not host:
            raise ValueError("端点缺少主机")
        defaults = {"": 443, "https": 443, "http": 80, "ssh": 22, "git": 9418}
        if port is None:
            if scheme not in defaults:
                raise ValueError("该 URL 协议必须显式指定端口")
            port = defaults[scheme]
        if not 1 <= port <= 65535:
            raise ValueError("端口必须在 1 至 65535 之间")
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            host = host.rstrip(".").encode("idna").decode("ascii").lower()
            labels = host.split(".")
            if len(host) > 253 or any(not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) for label in labels):
                raise ValueError("主机名格式非法")
            display_host = host
        else:
            host = str(address)
            display_host = "[{}]".format(host) if address.version == 6 else host
        return host, port, "{}:{}".format(display_host, port)
    except (UnicodeError, ValueError) as exc:
        raise ValueError("端点格式非法或包含凭据") from exc


def configured_network_preflight(config: dict[str, Any], endpoints: Optional[list[Any]] = None) -> list[dict[str, Any]]:
    """只对调用方指定的实际端点做限时 DNS 与 TCP 检查，不执行 HTTP 或安装工具。

    一参数调用只检查标记为远程且实际必需的结构化端点；批量门禁传入已经选中的端点，
    避免仅因旧版字符串配置了默认公网地址就联网。输出不包含 URL 路径、查询参数或凭据。
    """
    import queue
    import threading

    settings = config.get("preflight", {})
    if not isinstance(settings, dict):
        raise ConfigurationError("preflight 必须是对象")
    if endpoints is None:
        configured = settings.get("network_endpoints", [])
        if not isinstance(configured, list):
            raise ConfigurationError("preflight.network_endpoints 必须是数组")
        endpoints = [item for item in configured if isinstance(item, dict) and item.get("required") is True and item.get("source", "remote") == "remote"]
    if not isinstance(endpoints, list):
        raise ConfigurationError("preflight.network_endpoints 必须是数组")
    timeout = settings.get("network_timeout_sec", 3)
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or not 0.05 <= timeout <= 10:
        raise ConfigurationError("preflight.network_timeout_sec 必须为 0.05 至 10 秒")
    results = []
    for raw in endpoints:
        endpoint = raw.get("endpoint") if isinstance(raw, dict) else raw
        try:
            host, port, display = _network_endpoint_parts(endpoint)
        except ValueError:
            results.append({"endpoint": "<invalid>", "environment": "host", "ok": False, "status": "INVALID_ENDPOINT", "error": "端点格式非法或包含凭据", "resolved_addresses": []})
            continue
        result: dict[str, Any] = {"endpoint": display, "host": host, "port": port, "environment": "host", "ok": False, "resolved_addresses": []}
        answer: queue.Queue[Any] = queue.Queue(maxsize=1)

        def resolve(name: str = host, service: int = port, target: Any = answer) -> None:
            try:
                target.put((True, socket.getaddrinfo(name, service, type=socket.SOCK_STREAM)))
            except (OSError, ValueError, UnicodeError) as exc:
                target.put((False, exc))

        # getaddrinfo 不受 socket 超时控制；守护线程使不可用 DNS 不会无限阻塞预检。
        threading.Thread(target=resolve, daemon=True).start()
        try:
            resolved, value = answer.get(timeout=float(timeout))
        except queue.Empty:
            result.update({"status": "DNS_FAILED", "error": "DNS 解析超时"})
            results.append(result)
            continue
        if not resolved or not value:
            result.update({"status": "DNS_FAILED", "error": "DNS 解析失败"})
            results.append(result)
            continue
        result["resolved_addresses"] = sorted({item[4][0] for item in value})
        deadline = time.monotonic() + float(timeout)
        for family, socktype, protocol, _, sockaddr in value[:16]:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                with socket.socket(family, socktype, protocol) as connection:
                    connection.settimeout(remaining)
                    connection.connect(sockaddr)
                result.update({"ok": True, "status": "REACHABLE", "connected_address": sockaddr[0]})
                break
            except (OSError, OverflowError):
                continue
        if not result["ok"]:
            result.update({"status": "CONNECTION_FAILED", "error": "TCP 连接失败或超时"})
        results.append(result)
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
    raw_candidates: list[Any] = [{"source": entry.get("source", "remote"), "reference": entry.get("reference")}]
    alternatives = entry.get("allowed_candidates", [])
    if not isinstance(alternatives, list):
        raise ConfigurationError("allowed_candidates 必须是数组")
    raw_candidates.extend(alternatives)
    candidates: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for raw in raw_candidates:
        item = {"source": "remote", "reference": raw} if isinstance(raw, str) else raw
        if not isinstance(item, dict):
            continue
        source, reference = item.get("source", "remote"), item.get("reference", item.get("image"))
        if source not in {"local", "remote"} or not isinstance(reference, str) or not reference or len(reference) > 2048 or any(ord(char) < 32 or ord(char) == 127 for char in reference):
            raise ConfigurationError("依赖候选项必须包含 source(local/remote) 和合法 reference")
        image_kind = entry.get("dependency") in {"source_image", "base_image", "buildkit_runtime", "build_image", "test_image", "test_service_image"}
        if source == "local" and not image_kind:
            if "://" in reference:
                raise ConfigurationError("本地依赖必须是本地路径，不得为 URL")
        elif "://" in reference and not image_kind:
            try:
                _network_endpoint_parts(reference)
            except ValueError as exc:
                raise ConfigurationError("依赖候选 URL 格式非法或包含凭据") from exc
        elif not re.fullmatch(r"[A-Za-z0-9./_:@\[\]-]+", reference) or ("@" in reference and not re.search(r"@sha256:[0-9a-fA-F]{64}$", reference)):
            raise ConfigurationError("依赖候选 reference 格式非法或包含凭据")
        candidate = {"source": source, "reference": reference}
        identity = (source, reference)
        if identity not in seen:
            candidates.append(candidate)
            seen.add(identity)
    if not candidates:
        raise ConfigurationError("依赖项未声明任何候选来源")
    return candidates


def _preflight_image_registry(reference: str) -> Optional[str]:
    """按 Docker 引用规则识别 Registry；单段 tag 和命名空间不是主机端口。"""
    if not isinstance(reference, str) or not reference or "://" in reference or any(not part for part in reference.split("/")):
        return None
    first, separator, _ = reference.partition("/")
    if not separator or not ("." in first or ":" in first or first.lower() == "localhost" or first.startswith("[")):
        return "registry-1.docker.io"
    try:
        host, port, _ = _network_endpoint_parts(first)
    except ValueError:
        return None
    if host in {"docker.io", "index.docker.io", "registry-1.docker.io"} and port == 443:
        return "registry-1.docker.io"
    return first


def _preflight_registry_endpoint(endpoint: str) -> str:
    """Docker Hub 的常用名称对应同一个实际 Registry 端点。"""
    host, port, normalized = _network_endpoint_parts(endpoint)
    if host in {"docker.io", "index.docker.io", "registry-1.docker.io"} and port == 443:
        return "registry-1.docker.io:443"
    return normalized


def _declared_image_registry(entry: dict[str, Any], reference: str) -> bool:
    """允许引用确定的默认 Docker Hub；显式端点仍必须与实际 Registry 一致。"""
    actual = _preflight_image_registry(reference)
    declared = _preflight_endpoint_for_dependency(entry, reference)
    if actual is None or declared is None:
        return False
    try:
        return _preflight_registry_endpoint(actual) == _preflight_registry_endpoint(declared)
    except ValueError:
        return False


def buildkit_runtime_probe(plan: Any, task: Optional[SingleImageTask] = None, *, allow_remote: bool = True) -> dict[str, Any]:
    """先检查许可候选的本地缓存，再按确认顺序检查远程 BuildKit 镜像。"""
    entries = dependency_entries(plan) if task is None else dependency_entries_for_task(plan, task, "buildkit_runtime")
    entries = [item for item in entries if item.get("dependency") == "buildkit_runtime"]
    if len(entries) != 1:
        return {"status": "plan_missing" if not entries else "plan_ambiguous", "attempts": [], "selected": None}
    entry = entries[0]
    candidates = dependency_candidates(entry)
    attempts = []
    # 控制器创建 Builder 时也复用本函数；先遍历全部许可缓存，确保不会重新访问首个远程源。
    for candidate in candidates:
        reference = candidate["reference"]
        code, output = command_output(["docker", "image", "inspect", reference], timeout=15)
        local_status = "local_available" if code == 0 else _docker_failure_status(output, "local_missing")
        attempts.append({"source": candidate["source"], "reference": reference, "operation": "docker image inspect", "returncode": code, "result": local_status, "evidence": redact_text(output[:1000])})
        if code == 0:
            return {"status": "local_available", "attempts": attempts, "selected": {"source": "local", "reference": reference}}
        if local_status in {"TOOL_MISSING", "DOCKER_PERMISSION_DENIED", "DOCKER_DAEMON_UNAVAILABLE"}:
            return {"status": local_status, "attempts": attempts, "selected": None}
    # 同一调用者后续可能在构建阶段再次调用本函数；不能改变 Docker 实际构建/拉取引用。
    # BuildKit 使用 selected reference，可安全复用其已许可备用候选。
    for candidate in candidates:
        if candidate["source"] != "remote":
            continue
        reference = candidate["reference"]
        if not allow_remote:
            attempts.append({"source": "remote", "reference": reference, "operation": "validate authentication", "result": "AUTHENTICATION_UNCONFIRMED", "evidence": "需要确认认证状态后才访问远程候选"})
            continue
        if not _declared_image_registry(entry, reference):
            attempts.append({"source": "remote", "reference": reference, "operation": "validate registry", "result": "UNDECLARED_REGISTRY", "evidence": "镜像引用无效或与已声明 Registry 端点不一致，未访问网络"})
            continue
        code, output = command_output(["docker", "manifest", "inspect", reference], timeout=30)
        text = output.lower()
        result = "reachable" if code == 0 else _docker_failure_status(output, "authentication_required" if any(token in text for token in ("401", "403", "unauthorized", "denied")) else "not_found" if any(token in text for token in ("manifest unknown", "name unknown", "not found")) else "unreachable")
        attempts.append({"source": "remote", "reference": reference, "operation": "docker manifest inspect", "returncode": code, "result": result, "evidence": redact_text(output[:1000])})
        if result == "reachable":
            return {"status": "remote_reachable", "attempts": attempts, "selected": candidate}
    status = attempts[-1]["result"] if attempts and attempts[-1]["result"] in {"AUTHENTICATION_UNCONFIRMED", "UNDECLARED_REGISTRY", "TOOL_MISSING", "DOCKER_PERMISSION_DENIED", "DOCKER_DAEMON_UNAVAILABLE"} else "unavailable"
    return {"status": status, "attempts": attempts, "selected": None}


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


def task_registry_probe(task: SingleImageTask, plan: Any, *, allow_remote: bool = True) -> dict[str, Any]:
    """先检查实际源镜像的本地缓存，再按顺序检查已允许的远程候选。"""
    entries = dependency_entries_for_task(plan, task, "source_image")
    if len(entries) != 1:
        return {"status": "plan_missing" if not entries else "plan_ambiguous", "attempts": [], "selected": None, "evidence": "源镜像必须为该任务声明唯一 dependency=source_image 项"}
    entry = entries[0]
    candidates = dependency_candidates(entry)
    if candidates[0]["reference"] != task.source_image:
        return {"status": "plan_mismatch", "attempts": [], "selected": None, "evidence": "源镜像任务字段与已确认 dependency_acquisition_plan 不一致"}
    attempts = []
    # 后续执行引用 task.source_image：仅当该引用本身命中本地缓存时可视为无需拉取。
    candidate = candidates[0]
    reference = candidate["reference"]
    code, output = command_output(["docker", "image", "inspect", reference], timeout=15)
    local_status = "local_available" if code == 0 else _docker_failure_status(output, "local_missing")
    attempts.append({"source": candidate["source"], "reference": reference, "operation": "docker image inspect", "returncode": code, "result": local_status, "evidence": redact_text(output[:1000])})
    if code == 0:
        return {"status": "local_available", "attempts": attempts, "selected": {"source": "local", "reference": reference}, "evidence": attempts[-1]["evidence"]}
    if local_status in {"TOOL_MISSING", "DOCKER_PERMISSION_DENIED", "DOCKER_DAEMON_UNAVAILABLE"}:
        return {"status": local_status, "attempts": attempts, "selected": None, "evidence": attempts[-1]["evidence"]}
    for candidate in candidates:
        if candidate["source"] != "remote":
            continue
        reference = candidate["reference"]
        if not allow_remote:
            attempts.append({"source": "remote", "reference": reference, "operation": "validate authentication", "result": "AUTHENTICATION_UNCONFIRMED", "evidence": "需要确认认证状态后才访问远程候选"})
            continue
        if not _declared_image_registry(entry, reference):
            attempts.append({"source": "remote", "reference": reference, "operation": "validate registry", "result": "UNDECLARED_REGISTRY", "evidence": "镜像引用无效或与已声明 Registry 端点不一致，未访问网络"})
            continue
        code, output = command_output(["docker", "manifest", "inspect", reference], timeout=30)
        text = output.lower()
        status = "reachable" if code == 0 else _docker_failure_status(output, "authentication_required" if any(token in text for token in ("401", "403", "unauthorized", "denied")) else "not_found" if any(token in text for token in ("manifest unknown", "name unknown", "not found")) else "unreachable")
        attempts.append({"source": "remote", "reference": reference, "operation": "docker manifest inspect", "returncode": code, "result": status, "evidence": redact_text(output[:1000])})
        if status == "reachable":
            return {"status": status, "attempts": attempts, "selected": candidate, "evidence": attempts[-1]["evidence"]}
    status = "local_closure_missing" if all(candidate["source"] == "local" for candidate in candidates) else "unavailable"
    if attempts and attempts[-1]["result"] in {"AUTHENTICATION_UNCONFIRMED", "UNDECLARED_REGISTRY", "TOOL_MISSING", "DOCKER_PERMISSION_DENIED", "DOCKER_DAEMON_UNAVAILABLE"}:
        status = attempts[-1]["result"]
    return {"status": status, "attempts": attempts, "selected": None, "evidence": attempts[-1]["evidence"] if attempts else "无候选来源"}


def task_local_image_dependencies(plan: Any, task: SingleImageTask) -> list[dict[str, Any]]:
    # BuildKit runtime 由 Docker daemon 启动，不属于 builder 内部解析的镜像。
    image_types = {"base_image", "build_image"}
    return [entry for entry in dependency_entries_for_task(plan, task) if entry.get("dependency") in image_types and any(candidate["source"] == "local" for candidate in dependency_candidates(entry))]


def _oci_layout_file(root: Path, relative: str, description: str) -> Path:
    """拒绝 OCI 路径中的符号链接和非普通文件。"""
    path = root
    for part in Path(relative).parts:
        path = path / part
        if path.is_symlink():
            raise ConfigurationError("{}包含符号链接".format(description))
    if not path.is_file() or not os.access(path, os.R_OK):
        raise ConfigurationError("{}缺失或不可读".format(description))
    return path


def validate_local_oci_layout(value: Any, required_platforms: Optional[set[str]] = None) -> dict[str, Any]:
    """校验目标平台所需的 OCI 描述符、配置和镜像层，不访问 Registry。"""
    if not isinstance(value, str) or not Path(value).is_absolute() or any(char in value for char in ("\x00", "\r", "\n", ":", "@")):
        raise ConfigurationError("oci_layout 必须是绝对本地路径，且不得包含 : 或 @")
    root = Path(value)
    for path in (root, *root.parents):
        if path.is_symlink():
            raise ConfigurationError("oci_layout 路径不得包含符号链接")
    validate_task_input_path(value, "oci_layout", directory=True)
    required = required_platforms if required_platforms is not None else {"linux/arm64"}
    if not required or any(not re.fullmatch(r"[a-z0-9]+/[a-z0-9_]+(?:/[a-z0-9]+)?", item) for item in required):
        raise ConfigurationError("OCI 依赖的平台无法静态确定")

    def read_metadata(relative: str) -> dict[str, Any]:
        path = _oci_layout_file(root, relative, "OCI 元数据")
        require_regular_file(path, "OCI 元数据")
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValueError) as exc:
            raise ConfigurationError("OCI 元数据不是有效 JSON") from exc
        if not isinstance(data, dict):
            raise ConfigurationError("OCI 元数据必须是对象")
        return data

    if read_metadata("oci-layout").get("imageLayoutVersion") != "1.0.0":
        raise ConfigurationError("不支持的 OCI layout 版本")
    index = read_metadata("index.json")
    manifests = index.get("manifests")
    if index.get("schemaVersion") != 2 or not isinstance(manifests, list) or len(manifests) != 1:
        raise ConfigurationError("OCI 布局必须恰好包含一个镜像描述符")

    checked: dict[str, int] = {}

    def blob(descriptor: Any, *, metadata: bool = False) -> Path:
        if not isinstance(descriptor, dict) or not re.fullmatch(r"sha256:[0-9a-f]{64}", str(descriptor.get("digest", ""))):
            raise ConfigurationError("OCI 描述符缺少合法 sha256 摘要")
        size = descriptor.get("size")
        if type(size) is not int or size < 0:
            raise ConfigurationError("OCI 描述符大小无效")
        digest = descriptor["digest"]
        path = _oci_layout_file(root, "blobs/sha256/" + digest[7:], "OCI blob")
        try:
            if path.stat().st_size != size or (metadata and size > MAX_INPUT_FILE_BYTES):
                raise ConfigurationError("OCI blob 大小与描述符不一致或元数据过大")
            if digest not in checked:
                checksum = hashlib.sha256()
                with path.open("rb") as stream:
                    for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                        checksum.update(chunk)
                if checksum.hexdigest() != digest[7:]:
                    raise ConfigurationError("OCI blob 摘要校验失败")
                checked[digest] = size
        except OSError as exc:
            raise ConfigurationError("无法读取 OCI blob") from exc
        return path

    def matches(platform: dict[str, Any], requested: str) -> bool:
        parts = requested.split("/")
        return (platform.get("os") == parts[0] and platform.get("architecture") == parts[1]
                and (len(parts) == 2 or platform.get("variant") == parts[2]))

    indexes = {"application/vnd.oci.image.index.v1+json", "application/vnd.docker.distribution.manifest.list.v2+json"}
    images = {"application/vnd.oci.image.manifest.v1+json", "application/vnd.docker.distribution.manifest.v2+json"}
    platforms: set[str] = set()
    platform_digests: dict[str, str] = {}
    candidate_errors: list[str] = []

    def visit(descriptor: Any, depth: int = 0) -> None:
        if depth > 4 or len(checked) > 4096 or not isinstance(descriptor, dict):
            raise ConfigurationError("OCI 描述符嵌套过深或数量过多")
        declared = descriptor.get("platform")
        if declared is not None and (not isinstance(declared, dict) or any(value is not None and not isinstance(value, str) for value in (declared.get("os"), declared.get("architecture"), declared.get("variant")))):
            raise ConfigurationError("OCI 描述符的平台格式无效")
        if isinstance(declared, dict) and declared.get("os") and declared.get("architecture"):
            if not any(matches(declared, requested) for requested in required):
                return  # 本地导出可能只含目标平台，不要求其他平台的 blob。
        media_type = descriptor.get("mediaType")
        path = blob(descriptor, metadata=True)
        try:
            document = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValueError) as exc:
            raise ConfigurationError("OCI manifest 不是有效 JSON") from exc
        if not isinstance(document, dict) or document.get("schemaVersion") != 2:
            raise ConfigurationError("OCI manifest 格式无效")
        if media_type in indexes:
            children = document.get("manifests")
            if not isinstance(children, list) or not children or len(children) > 4096:
                raise ConfigurationError("OCI 索引不包含镜像或描述符过多")
            for child in children:
                try:
                    visit(child, depth + 1)
                except ConfigurationError as exc:
                    # 多架构导出可只有其中一个同平台 manifest 完整；保留错误供缺失平台时解释。
                    candidate_errors.append(str(exc))
            return
        if media_type not in images or not isinstance(document.get("layers"), list):
            raise ConfigurationError("不支持的 OCI 镜像 manifest")
        config_path = blob(document.get("config"), metadata=True)
        try:
            config = json.loads(config_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValueError) as exc:
            raise ConfigurationError("OCI 镜像配置不是有效 JSON") from exc
        if not isinstance(config, dict) or not isinstance(config.get("os"), str) or not isinstance(config.get("architecture"), str) or (config.get("variant") is not None and not isinstance(config["variant"], str)):
            raise ConfigurationError("OCI 镜像配置缺少平台或 variant 格式无效")
        if isinstance(declared, dict) and (declared.get("os") != config["os"] or declared.get("architecture") != config["architecture"] or (declared.get("variant") and config.get("variant") and declared["variant"] != config["variant"])):
            raise ConfigurationError("OCI manifest 与配置的平台不一致")
        actual = {"os": config["os"], "architecture": config["architecture"], "variant": config.get("variant") or (declared or {}).get("variant")}
        selected = [requested for requested in required if matches(actual, requested)]
        if not selected:
            return
        for layer in document["layers"]:
            blob(layer)
        platform_name = actual["os"] + "/" + actual["architecture"]
        if actual["variant"]:
            platform_name += "/" + str(actual["variant"])
        platforms.add(platform_name)
        for requested in selected:
            platform_digests.setdefault(requested, descriptor["digest"])

    visit(manifests[0])
    missing = sorted(required.difference(platform_digests))
    if missing:
        detail = "；候选镜像校验失败: " + candidate_errors[-1] if candidate_errors else ""
        raise ConfigurationError("OCI 布局缺少所需平台: " + ", ".join(missing) + detail)
    return {"path": str(root), "digest": manifests[0]["digest"], "platforms": sorted(platforms), "platform_digests": platform_digests, "checked_blobs": len(checked)}


def local_builder_image_closure(task: SingleImageTask, plan: Any, closure: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """逐项确认实际使用的本地 FROM/COPY --from 可由 OCI 布局提供。"""
    closure = closure if closure is not None else dockerfile_dependency_preflight(task, plan)
    entries = task_local_image_dependencies(plan, task)
    references = list(dict.fromkeys(closure.get("base_images", []) + closure.get("copy_from_images", [])))
    if task.migration_mode == "image_reconstruction" and closure.get("mode") == "not_applicable":
        # 重构时 Dockerfile 尚不存在，所有已声明本地镜像都可能被生成的 Dockerfile 使用。
        references = list(dict.fromkeys(candidate["reference"] for entry in entries for candidate in dependency_candidates(entry) if candidate["source"] == "local"))
    images: list[dict[str, Any]] = []
    errors: list[str] = []
    for reference in references:
        found = [entry for entry in entries if any(candidate["reference"] == reference and candidate["source"] == "local" for candidate in dependency_candidates(entry))]
        if not found:
            continue
        if len(found) != 1 or not found[0].get("oci_layout"):
            errors.append("LOCAL_IMAGE_CLOSURE_UNVERIFIED：{} 缺少唯一且可验证的本地 oci_layout；Docker daemon 缓存不足以证明独立 BuildKit 可离线解析（依赖条目字段示例见 references/batch_migration.md 第 2 节）".format(redact_text(reference)))
            continue
        try:
            platforms = set(closure.get("image_platforms", {}).get(reference, ["linux/arm64"]))
            layout = validate_local_oci_layout(found[0]["oci_layout"], platforms)
            if "@sha256:" in reference:
                requested_digest = "sha256:" + reference.rsplit("@sha256:", 1)[1].lower()
                if requested_digest not in {layout["digest"], *layout["platform_digests"].values()}:
                    raise ConfigurationError("镜像引用的摘要与 OCI 布局不一致")
                layout["context_digest"] = requested_digest
            else:
                # 单平台时直接绑定已验证的可用 manifest，不依赖索引中其他同平台候选。
                layout["context_digest"] = next(iter(layout["platform_digests"].values())) if len(platforms) == 1 else layout["digest"]
        except (ConfigurationError, OSError) as exc:
            errors.append("LOCAL_IMAGE_CLOSURE_UNVERIFIED：{} 的 oci_layout 无效：{}".format(redact_text(reference), redact_text(str(exc))))
            continue
        images.append({"reference": reference, **layout})
    status = "BLOCKED_UNVERIFIED" if errors else "VERIFIED_OCI_LAYOUT" if images else "NOT_REQUIRED"
    return {"status": status, "images": images, "errors": errors}


def dockerfile_dependency_preflight(task: SingleImageTask, plan: Any) -> dict[str, Any]:
    """逐项校验 Dockerfile 基础镜像和构建依赖；无法证明闭包时阻止派发。"""
    if not task.build_context:
        return {"mode": "not_applicable", "base_images": [], "network_sensitive_lines": [], "inspected": [], "errors": []}
    dockerfile = Path(task.build_context).expanduser() / "Dockerfile"
    if not dockerfile.is_file():
        return {"mode": "not_applicable", "base_images": [], "network_sensitive_lines": [], "inspected": [], "errors": []}
    try:
        content = dockerfile.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {"mode": "unknown", "base_images": [], "network_sensitive_lines": [], "inspected": [], "errors": ["无法读取构建上下文中的 Dockerfile"]}
    entries = dependency_entries_for_task(plan, task)
    local_only = bool(entries) and all(candidate["source"] == "local" for entry in entries for candidate in dependency_candidates(entry))
    errors: list[str] = []
    inspected: list[dict[str, Any]] = []
    aliases: set[str] = set()
    base_images: list[str] = []
    copy_from_images: list[str] = []
    image_platforms: dict[str, set[str]] = {}
    stages = 0
    current_platform = "linux/arm64"
    logical_content = re.sub(r"\\\r?\n[ \t]*", " ", content)
    for line in logical_content.splitlines():
        line = line.strip()
        match = re.match(r"(?i)^FROM\s+(?:--platform=([^\s]+)\s+)?([^\s]+)(?:\s+AS\s+([^\s]+))?", line)
        if match:
            platform, image, alias = match.groups()
            current_platform = "linux/arm64" if platform in (None, "$TARGETPLATFORM", "${TARGETPLATFORM}") else platform
            if image.lower() != "scratch" and image.lower() not in aliases:
                base_images.append(image)
                image_platforms.setdefault(image, set()).add(current_platform)
            stages += 1
            if alias:
                aliases.add(alias.lower())
            continue
        match = re.match(r"(?i)^COPY\s+(?:--[^\s]+\s+)*?--from(?:=|\s+)([^\s]+)", line)
        if match:
            image = match.group(1)
            if image.isdigit():
                if int(image) >= stages:
                    errors.append("Dockerfile COPY --from 引用不存在的构建阶段")
            elif image.lower() not in aliases:
                copy_from_images.append(image)
                image_platforms.setdefault(image, set()).add(current_platform)
    extra_network_pattern = re.compile(r"(?i)^\s*(?:RUN\s+.*\b(?:curl|wget|git\s+clone|svn\s+checkout)\b|ADD\s+https?://)")
    network_sensitive_lines = [redact_text(line.strip()) for line in logical_content.splitlines() if DOCKERFILE_NETWORK_PATTERN.search(line) or extra_network_pattern.search(line)]
    if local_only and re.search(r"(?im)^\s*#\s*syntax\s*=", content):
        errors.append("Dockerfile 外部 frontend 无法证明仅本地解析，拒绝隐式联网")
    if local_only and re.search(r"(?im)^\s*RUN\s+--network(?:=|\s+)(?!none(?:\s|$))", logical_content):
        errors.append("本地依赖任务的 Dockerfile RUN 不允许覆盖离线网络模式")
    base_entries = [entry for entry in entries if entry.get("dependency") in {"base_image", "build_image"}]
    for image in dict.fromkeys(base_images + copy_from_images):
        if "$" in image:
            errors.append("Dockerfile FROM 使用变量，无法确定实际基础镜像")
            continue
        matching = [entry for entry in base_entries if any(candidate["reference"] == image for candidate in dependency_candidates(entry))]
        if len(matching) != 1:
            errors.append("Dockerfile 基础或 COPY --from 镜像 {} 必须有唯一 base_image/build_image 依赖".format(redact_text(image)))
            continue
        if matching[0].get("oci_layout") and any(candidate["source"] == "local" and candidate["reference"] == image for candidate in dependency_candidates(matching[0])):
            # OCI 闭包由 local_builder_image_closure 校验，不要求镜像同时存在于 daemon 缓存。
            inspected.append({"reference": image, "operation": "oci layout", "result": "pending_verification"})
            continue
        code, output = command_output(["docker", "image", "inspect", image], timeout=15)
        missing = _docker_failure_status(output, "local_closure_missing" if any(candidate["source"] == "local" and candidate["reference"] == image for candidate in dependency_candidates(matching[0])) else "will_fetch_remotely")
        result = "local_available" if code == 0 else missing
        inspected.append({"reference": image, "operation": "docker image inspect", "returncode": code, "result": result, "evidence": redact_text(output[:1000])})
        if result not in {"local_available", "will_fetch_remotely"}:
            errors.append("Dockerfile 基础镜像 {} 不可用: {}".format(redact_text(image), result))
    package_entries = [entry for entry in entries if entry.get("dependency") in {"package_source", "build_dependency", "build_package"}]
    if network_sensitive_lines and not package_entries:
        errors.append("Dockerfile 存在可能联网的安装命令，但未声明实际构建依赖来源")
    elif network_sensitive_lines and not any(candidate["source"] == "remote" for entry in package_entries for candidate in dependency_candidates(entry)):
        # 常见包管理器的显式离线开关可自动识别；其他命令不能仅凭本地来源猜测闭包。
        offline_pattern = re.compile(r"(?i)^\s*RUN\s+pip(?:3)?\s+install\b[^;&|]*\s--no-index(?:\s|$)")
        if any(not offline_pattern.search(line) for line in network_sensitive_lines):
            errors.append("Dockerfile 存在可能联网的安装命令；本地依赖不能证明安装命令使用离线闭包")
    return {"mode": "local_only" if local_only else "remote_allowed", "base_images": base_images, "copy_from_images": copy_from_images, "image_platforms": {key: sorted(value) for key, value in image_platforms.items()}, "network_sensitive_lines": network_sensitive_lines, "inspected": inspected, "errors": errors}


def builder_name_for(task: SingleImageTask) -> str:
    # task_id 允许 128 字符，清洗截断后不同任务可能得到相同前缀；
    # 追加 task_id 的稳定哈希短后缀，保证并发任务 builder 名互斥，
    # 避免任务 B 复用/误删任务 A 正在使用的同名 BuildKit builder。
    stem = _TASK_ID_SANITIZER.sub("-", task.task_id.lower())[:45]
    digest = hashlib.sha256(task.task_id.encode("utf-8")).hexdigest()[:8]
    return "imgmig-{}-{}".format(stem, digest)


def validate_task_input_path(value: str, label: str, *, directory: bool = False) -> None:
    if not isinstance(value, str) or not value or len(value) > 4096 or any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise ConfigurationError("{}必须是合法的非空路径".format(label))
    path = Path(value).expanduser()
    if path.is_symlink() or not path.exists() or (directory and not path.is_dir()) or (not directory and not path.is_file()):
        expected = "目录" if directory else "普通文件"
        raise ConfigurationError("{}必须存在且为非符号链接的{}: {}".format(label, expected, redact_text(value)))
    mode = os.R_OK | (os.X_OK if directory else 0)
    if not os.access(path, mode):
        raise ConfigurationError("{}不可读取{}: {}".format(label, "或遍历" if directory else "", redact_text(value)))
    try:
        if directory:
            with os.scandir(path):
                pass
        else:
            with path.open("rb"):
                pass
    except OSError as exc:
        raise ConfigurationError("{}不可读取{}: {}".format(label, "或遍历" if directory else "", redact_text(value))) from exc


def validate_build_context_tree(source: Path) -> None:
    """拒绝不可读内容及符号链接，避免复制上下文时才发现权限不足。"""
    def walk_error(exc: OSError) -> None:
        raise ConfigurationError("无法遍历构建上下文: " + redact_text(str(exc))) from exc

    seen = 0
    for root, directories, files in os.walk(source, followlinks=False, onerror=walk_error):
        for name in directories + files:
            seen += 1
            if seen > 100000:
                raise ConfigurationError("构建上下文文件数量超过 100000，拒绝处理以防资源耗尽")
            path = Path(root) / name
            if path.is_symlink():
                raise ConfigurationError("构建上下文不允许符号链接: " + redact_text(str(path)))
            is_directory = name in directories
            if not is_directory and not path.is_file():
                raise ConfigurationError("构建上下文只允许普通文件或目录: " + redact_text(str(path)))
            mode = os.R_OK | (os.X_OK if is_directory else 0)
            if not os.access(path, mode):
                raise ConfigurationError("构建上下文内容不可读取或遍历: " + redact_text(str(path)))
            if not is_directory:
                try:
                    with path.open("rb"):
                        pass
                except OSError as exc:
                    raise ConfigurationError("构建上下文文件不可读取: " + redact_text(str(path))) from exc


def _preflight_endpoint_for_dependency(entry: dict[str, Any], reference: str) -> Optional[str]:
    """仅从已许可的实际远程来源提取端点，不把 Docker tag 当作端口。"""
    explicit = entry.get("endpoint") if entry.get("reference", entry.get("image")) == reference else None
    for alternative in entry.get("allowed_candidates", []):
        if isinstance(alternative, dict) and alternative.get("reference", alternative.get("image")) == reference and "endpoint" in alternative:
            explicit = alternative["endpoint"]
            break
    kind = entry.get("dependency", "")
    if kind in {"source_image", "base_image", "buildkit_runtime", "build_image", "test_image", "test_service_image"}:
        if explicit is None:
            return _preflight_image_registry(reference)
        if not isinstance(explicit, str):
            return ""
        try:
            if _preflight_registry_endpoint(explicit) == "registry-1.docker.io:443":
                return "registry-1.docker.io"
        except ValueError:
            pass
        return explicit
    if explicit is not None:
        return explicit if isinstance(explicit, str) else ""
    if "://" in reference:
        return reference
    # 软件包名称不是主机名；未声明 endpoint 时不能猜测网络服务。
    return None


def _preflight_test_requirements(task: SingleImageTask, settings: dict[str, Any], plan: Any) -> dict[str, Any]:
    """校验测试闭包、数据和认证声明，不读取或记录 secret 的值。"""
    all_specs = settings.get("test_requirements", {})
    if not isinstance(all_specs, dict):
        raise ConfigurationError("preflight.test_requirements 必须按 task_id 映射")
    spec = all_specs.get(task.task_id, {})
    if not isinstance(spec, dict):
        raise ConfigurationError("任务测试要求必须是对象: " + task.task_id)
    errors: list[str] = []
    entries = dependency_entries_for_task(plan, task)
    test_entries = [entry for entry in entries if entry.get("dependency") in {"test_image", "test_service_image", "test_dependency", "test_package", "test_service"}]
    expected = spec.get("dependency_references")
    if not isinstance(task.test_requirement, str) or not task.test_requirement.strip():
        errors.append("测试要求未知：必须提供 test_requirement 和结构化测试依赖、数据、认证声明")
    if spec.get("dependencies_complete") is not True or not isinstance(expected, list) or not all(isinstance(item, str) and item and len(item) <= 2048 and not any(ord(char) < 32 or ord(char) == 127 for char in item) for item in expected) or len(set(expected)) != len(expected):
        errors.append("测试依赖闭包未知：必须确认 dependencies_complete 并提供 dependency_references 数组")
        expected = []
    planned = [candidate["reference"] for entry in test_entries for candidate in dependency_candidates(entry)[:1]]
    if set(expected) != set(planned) or len(planned) != len(set(planned)):
        errors.append("测试依赖清单与 dependency_acquisition_plan 不一致")
    local_checked = []
    for entry in test_entries:
        candidates = dependency_candidates(entry)
        candidate = candidates[0]
        reference = candidate["reference"]
        if entry.get("dependency") in {"test_image", "test_service_image"}:
            code, output = command_output(["docker", "image", "inspect", reference], timeout=15)
            status = "local_available" if code == 0 else _docker_failure_status(output, "local_closure_missing" if candidate["source"] == "local" else "will_fetch_remotely")
        elif candidate["source"] == "remote":
            continue
        elif entry.get("dependency") == "test_service":
            status = "LOCAL_SERVICE_UNVERIFIED"
        else:
            path = Path(reference).expanduser()
            try:
                is_directory = path.is_dir()
                validate_task_input_path(reference, "本地测试依赖", directory=is_directory)
                if is_directory:
                    validate_build_context_tree(path)
                status = "local_available"
            except ConfigurationError:
                status = "local_closure_missing"
        local_checked.append({"reference": redact_text(reference), "status": status})
        if status not in {"local_available", "will_fetch_remotely"}:
            errors.append("本地测试依赖不可用: {} ({})".format(redact_text(reference), status))
    data_required = spec.get("data_required")
    data_paths = spec.get("data_paths")
    if not isinstance(data_required, bool) or not isinstance(data_paths, list) or not all(isinstance(item, str) and item and len(item) <= 4096 and not any(ord(char) < 32 or ord(char) == 127 for char in item) for item in data_paths):
        errors.append("测试数据要求未知：必须明确 data_required 和 data_paths")
        data_paths = []
    elif data_required and not data_paths:
        errors.append("测试所需数据缺失：data_paths 不能为空")
    elif not data_required and data_paths:
        errors.append("data_required=false 与 data_paths 不一致")
    for value in data_paths:
        try:
            path = Path(value).expanduser()
            is_directory = path.is_dir()
            validate_task_input_path(value, "测试数据", directory=is_directory)
            if is_directory:
                validate_build_context_tree(path)
        except ConfigurationError as exc:
            errors.append(str(exc))
    auth_required = spec.get("auth_required")
    method = spec.get("auth_method")
    configured = spec.get("auth_configured")
    methods = {"docker_credential_helper", "docker_login", "ci_secret", "external"}
    if not isinstance(auth_required, bool):
        errors.append("测试认证要求未知：必须明确 auth_required")
    elif auth_required and (not isinstance(method, str) or method not in methods or configured is not True):
        errors.append("测试认证未确认：需要已配置的 credential helper、docker login、CI Secret 或外部安全机制")
    elif not auth_required and (method not in (None, "none") or (configured is not None and not isinstance(configured, bool))):
        errors.append("测试认证声明不一致：无需认证时使用 auth_method=none")
    if auth_required is False and method in (None, "none") and (configured is None or isinstance(configured, bool)):
        method, configured = "none", True
    if not spec and errors:
        # 自愈提示：首次运行最常见的阻塞是不知道 test_requirements 的结构，直接给出可粘贴骨架。
        references = sorted(set(planned))
        refs_block = "".join("        - {}\n".format(redact_text(item)) for item in references)
        errors.append(
            "修复提示：将 <run-dir>/config/batch-migration.yaml 中已有的 `preflight.test_requirements` 空键整体替换为下列声明"
            "（这是该键的唯一位置；不要在 preflight 下其他位置新增第二个 test_requirements 键，重复键会被加载器直接拒绝；无依赖/数据也须显式）：\n"
            "  test_requirements:\n"
            "    {}:\n".format(task.task_id) +
            "      dependencies_complete: true\n"
            "      dependency_references:\n" + (refs_block if references else "        []\n") +
            "      data_required: false\n"
            "      data_paths: []\n"
            "      auth_required: false\n"
            "      auth_configured: true"
        )
    return {"ok": not errors, "errors": errors, "dependencies_complete": spec.get("dependencies_complete") is True, "dependency_references": [redact_text(item) for item in expected], "local_dependencies": local_checked, "data_required": data_required, "data_paths": [redact_text(item) for item in data_paths], "auth_required": auth_required, "auth_method": method if isinstance(method, str) and method in methods | {"none"} else None, "auth_configured": configured is True}


def _preflight_authentication_confirmed(auth: Any) -> bool:
    """认证与联网是两件事：明确声明匿名访问与安全认证均可。"""
    if not isinstance(auth, dict):
        return False
    required, method, configured = auth.get("auth_required"), auth.get("auth_method"), auth.get("auth_configured")
    if "auth_required" in auth and not isinstance(required, bool):
        return False
    if required is False:
        return method in (None, "none") and (configured is None or isinstance(configured, bool))
    if method == "none":
        return required is not True and configured is True
    return isinstance(method, str) and method in {"docker_credential_helper", "docker_login", "ci_secret", "external"} and configured is True


def _preflight_network_evidence(settings: dict[str, Any], network: list[dict[str, Any]], task_id: str, required: dict[str, set[str]], image_references: Optional[dict[str, set[str]]] = None) -> dict[str, Any]:
    """核对逐环境和逐端点的外部命令、时间与原始输出；不将宿主探测当作容器证据。"""
    raw_evidence = settings.get("probe_evidence", [])
    if not isinstance(raw_evidence, list):
        raise ConfigurationError("preflight.probe_evidence 必须是数组")

    def matches(candidate: Any, environment: str, endpoint: str, expected_reference: Optional[str] = None) -> bool:
        if not isinstance(candidate, dict) or candidate.get("environment") != environment or candidate.get("task_id") not in (task_id, "shared") or candidate.get("ok") is not True:
            return False
        source = candidate.get("evidence_path")
        if not isinstance(source, str) or not source or not Path(source).is_absolute():
            return False
        try:
            if _network_endpoint_parts(candidate.get("endpoint"))[2] != endpoint:
                return False
            validate_task_input_path(source, "网络探测证据")
            path = Path(source)
            require_regular_file(path, "网络探测证据")
            recorded = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(recorded, dict):
                return False
            observed = recorded.get("observed_at")
            now = time.time()
            if (recorded.get("task_id") != candidate.get("task_id") or recorded.get("environment") != environment
                    or _network_endpoint_parts(recorded.get("endpoint"))[2] != endpoint
                    or type(recorded.get("returncode")) is not int or recorded["returncode"] != 0
                    or isinstance(observed, bool) or not isinstance(observed, (int, float))
                    or not math.isfinite(observed) or observed < now - 86400 or observed > now + 300):
                return False
            command = recorded.get("command")
            if not isinstance(command, list) or not 3 <= len(command) <= 128 or not all(isinstance(arg, str) and arg and len(arg) <= 4096 and not any(ord(char) < 32 or ord(char) == 127 for char in arg) for arg in command):
                return False
            output_path = recorded.get("output_path")
            if not isinstance(output_path, str) or not Path(output_path).is_absolute():
                return False
            validate_task_input_path(output_path, "网络探测原始输出")
            output_file = Path(output_path)
            require_regular_file(output_file, "网络探测原始输出")
            output = output_file.read_text(encoding="utf-8")
            operation = recorded.get("operation")
            if environment == "image_pull":
                if operation != "docker pull" or command[:2] != ["docker", "pull"]:
                    return False
                reference = command[-1]
                entry = {"dependency": "source_image", "reference": reference}
                return ((expected_reference is None or reference == expected_reference)
                        and _declared_image_registry(entry, reference)
                        and _preflight_registry_endpoint(_preflight_endpoint_for_dependency(entry, reference)) == endpoint
                        and bool(re.search(r"(?im)^Status: (?:Downloaded newer image|Image is up to date) for " + re.escape(reference) + r"\s*$", output)))
            if not any(endpoint in arg for arg in command):
                return False
            if environment == "build":
                if operation != "docker buildx build" or command[:3] != ["docker", "buildx", "build"] or "--no-cache" not in command:
                    return False
                builder = recorded.get("builder")
                builder_args = [command[index + 1] for index, arg in enumerate(command[:-1]) if arg == "--builder"]
                builder_args.extend(arg.split("=", 1)[1] for arg in command if arg.startswith("--builder="))
                # 任务 Builder 在预检后创建。允许使用已有或临时的等效 Builder，避免循环门禁。
                if len(builder_args) > 1 or (builder_args and (not isinstance(builder, str) or builder != builder_args[0])):
                    return False
                if not builder_args and builder not in (None, "default"):
                    return False
            elif environment == "test":
                if operation != "docker run" or command[:2] != ["docker", "run"] or any(arg == "--privileged" or arg.startswith("--privileged=") for arg in command):
                    return False
            else:
                return False
            options: list[str] = []
            for index, arg in enumerate(command):
                if arg in {"--network", "--net"}:
                    if index + 1 >= len(command):
                        return False
                    options.append(command[index + 1])
                elif arg.startswith(("--network=", "--net=")):
                    options.append(arg.split("=", 1)[1])
            if len(options) > 1:
                return False
            actual_mode = options[0] if options else "bridge"
            if environment == "build" and actual_mode == "default":
                actual_mode = "bridge"
            if actual_mode not in {"bridge", "host"}:
                return False
            expected_mode = settings.get("network_modes", {}).get(environment)
            if expected_mode and actual_mode != expected_mode:
                return False
            # host 是额外授权：只接受显式选择，不能靠宿主 DNS 或证据自身推断。
            if actual_mode == "host" and expected_mode != "host":
                return False
            recorded_mode = recorded.get("network_mode")
            if recorded_mode is not None and recorded_mode != actual_mode:
                return False
            marker = r"(?<!\w)PREFLIGHT_TCP_OK[ \t]+" + re.escape(endpoint) + r"(?=$|\s)"
            return bool(re.search(marker, output, re.MULTILINE))
        except (ConfigurationError, OSError, UnicodeError, ValueError, TypeError, json.JSONDecodeError):
            return False

    results: dict[str, Any] = {}
    for environment in ("host", "image_pull", "build", "test"):
        endpoints = sorted(required.get(environment, set()))
        if not endpoints:
            results[environment] = {"required": False, "ok": True, "status": "NOT_REQUIRED", "endpoints": []}
            continue
        items = []
        for endpoint in endpoints:
            if environment == "host":
                found = next((item for item in network if item.get("endpoint") == endpoint), None)
                items.append({"endpoint": endpoint, "ok": bool(found and found.get("ok")), "status": found.get("status", "MISSING") if found else "MISSING"})
                continue
            if environment in {"build", "test"} and settings.get("network_modes", {}).get(environment) == "none":
                items.append({"endpoint": endpoint, "ok": False, "status": "NETWORK_MODE_NONE_CONFLICT", "evidence_path": None})
                continue
            reference_set = (image_references or {}).get(endpoint, set()) if environment == "image_pull" else set()
            references: list[Optional[str]] = sorted(reference_set) if reference_set else [None]
            for reference in references:
                evidence = next((candidate for candidate in raw_evidence if matches(candidate, environment, endpoint, reference)), None)
                valid = evidence is not None
                item = {"endpoint": endpoint, "ok": valid, "status": "EVIDENCE_AVAILABLE" if valid else "EVIDENCE_MISSING_OR_FAILED", "evidence_path": redact_text(evidence["evidence_path"]) if valid else None}
                if reference is not None:
                    item["reference"] = redact_text(reference)
                if environment == "build" and valid:
                    item["limitation"] = "采集 Builder 与任务专属 Builder 的驱动、网络和代理等效性需人工确认；任务 Builder 在预检后创建"
                items.append(item)
        results[environment] = {"required": True, "ok": all(item["ok"] for item in items), "status": "OK" if all(item["ok"] for item in items) else "BLOCKED", "endpoints": items}
    return results


def build_batch_preflight_plan(tasks: list[SingleImageTask], config: dict[str, Any], run_dir: Path, dependency_plan: Any = None, confirmation: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """生成可执行的统一门禁；未知信息、资源不足和缺失证据均不可派发。"""
    settings = config.get("preflight", {})
    scheduler = config.get("scheduler", {})
    if not isinstance(settings, dict) or not isinstance(scheduler, dict):
        raise ConfigurationError("preflight 和 scheduler 必须是对象")
    network_modes = configured_network_modes(config)
    entries = dependency_entries(dependency_plan)
    # 拒绝明文凭据，但允许安全机制的名称及是否已配置的布尔声明。
    def contains_secret(value: Any) -> bool:
        if isinstance(value, dict):
            safe_fields = {"auth_method", "auth_required", "auth_configured", "authentication_method", "authentication_required", "authentication_configured"}
            return any((key not in safe_fields and re.search(r"(?i)(password|passwd|token|secret|credential|authorization|api[_-]?key)", str(key))) or contains_secret(item) for key, item in value.items())
        if isinstance(value, list):
            return any(contains_secret(item) for item in value)
        return isinstance(value, str) and bool(re.search(r"(?i)(?:[a-z][a-z0-9+.-]*://[^/@\s]+@|[?&](?:password|token|secret|key)=|bearer\s+\S+)", value))
    def only_keys(value: Any, allowed: set[str]) -> bool:
        return isinstance(value, dict) and set(value).issubset(allowed)

    if contains_secret(dependency_plan) or contains_secret(settings.get("test_requirements", {})) or contains_secret(settings.get("remote_authentication", {})):
        raise ConfigurationError("依赖及认证声明不得包含凭据、认证头或带敏感参数的 URL")
    task_ids = {task.task_id for task in tasks}
    for entry in entries:
        scope = entry.get("task_id", "shared" if entry.get("dependency") == "buildkit_runtime" else None)
        if scope not in task_ids | {"shared"}:
            raise ConfigurationError("依赖项必须声明本批次 task_id 或 shared")
        dependency_candidates(entry)
    explicit_endpoints = settings.get("network_endpoints", [])
    if not isinstance(explicit_endpoints, list):
        raise ConfigurationError("preflight.network_endpoints 必须是数组")
    remote_authentication = settings.get("remote_authentication", {})
    if not isinstance(remote_authentication, dict):
        raise ConfigurationError("preflight.remote_authentication 必须按 task_id 或 shared 映射")
    auth_fields = {"auth_required", "auth_method", "auth_configured"}
    if any(scope not in task_ids | {"shared"} or not only_keys(value, auth_fields) for scope, value in remote_authentication.items()):
        raise ConfigurationError("远程认证只能按有效任务声明 auth_required、auth_method 和 auth_configured，不得包含其他信息")
    test_specs = settings.get("test_requirements", {})
    test_fields = {"dependencies_complete", "dependency_references", "data_required", "data_paths", "auth_required", "auth_method", "auth_configured"}
    if not isinstance(test_specs, dict) or any(task_id not in task_ids or not only_keys(value, test_fields) for task_id, value in test_specs.items()):
        raise ConfigurationError("测试声明只能包含已知任务的依赖、数据和安全认证状态字段")
    changes = settings.get("proposed_system_changes", [])
    if not isinstance(changes, list):
        raise ConfigurationError("preflight.proposed_system_changes 必须是数组")
    for change in changes:
        if not isinstance(change, dict) or not isinstance(change.get("command"), list):
            raise ConfigurationError("每个 proposed_system_changes 项必须包含 command 参数数组")
        validate_command(change["command"])

    docker = docker_preflight()
    resource_error = None
    try:
        resources = detect_resources(run_dir)
    except (OSError, ValueError) as exc:
        resources = {"cpu": None, "memory_total_mb": None, "memory_available_mb": None, "disk_free_mb": None, "inode_free": None}
        resource_error = "无法探测运行目录资源: {}".format(type(exc).__name__)
    capacity = calculate_safe_workers(resources, scheduler)
    global_errors = list(capacity.get("blockers", []))
    if "host" in network_modes.values():
        try:
            validate_network_confirmation(config, confirmation or {})
        except ConfigurationError as exc:
            global_errors.append(str(exc))
    if resource_error:
        global_errors.append(resource_error)
    if capacity["rejected_request"] and not global_errors:
        global_errors.append("宿主机资源无法确认: " + "; ".join(capacity["blockers"]))
    if not run_dir.is_dir() or not os.access(run_dir, os.R_OK | os.W_OK | os.X_OK):
        global_errors.append("运行目录不可读取、写入或遍历")
    if resources.get("inode_free") == 0:
        global_errors.append("运行目录所在文件系统没有可用 inode")

    existing_ports: set[str] = set()
    task_results = []
    all_required: dict[str, dict[str, set[str]]] = {}
    all_image_references: dict[str, dict[str, set[str]]] = {}
    endpoint_inputs: dict[str, Any] = {}
    image_types = {"source_image", "base_image", "buildkit_runtime", "build_image", "test_image", "test_service_image"}
    test_types = {"test_image", "test_service_image", "test_dependency", "test_package", "test_service"}
    buildkit_runtime: dict[str, Any] = {"status": "plan_missing", "attempts": [], "selected": None}
    for task in tasks:
        errors, warnings = list(global_errors), []
        required: dict[str, set[str]] = {name: set() for name in ("host", "image_pull", "build", "test")}
        all_required[task.task_id] = required
        image_references: dict[str, set[str]] = {}
        all_image_references[task.task_id] = image_references
        if task.migration_mode in {"dockerfile", "dockerfile_migration"} and not task.build_context:
            errors.append("Dockerfile 迁移缺少 build_context")
        elif task.migration_mode not in {"dockerfile", "dockerfile_migration", "image_reconstruction"}:
            errors.append("未知迁移方式: {}".format(redact_text(str(task.migration_mode))))
        invalid_context = False
        for label, value, directory in (("dockerfile_path", task.dockerfile_path, False), ("build_context", task.build_context, True), ("collected_data_path", task.collected_data_path, False)):
            if value is not None:
                try:
                    validate_task_input_path(value, label, directory=directory)
                    if label == "build_context":
                        validate_build_context_tree(Path(value).expanduser())
                except ConfigurationError as exc:
                    errors.append(str(exc))
                    invalid_context |= label == "build_context"
        if task.migration_mode in {"dockerfile", "dockerfile_migration"} and task.build_context and not invalid_context:
            try:
                validate_task_input_path(str(Path(task.build_context).expanduser() / "Dockerfile"), "构建上下文 Dockerfile")
            except ConfigurationError as exc:
                errors.append(str(exc))
                invalid_context = True
        overlap = sorted(existing_ports.intersection(task.host_ports))
        if overlap:
            errors.append("固定验证端口冲突: " + ", ".join(overlap))
        existing_ports.update(task.host_ports)
        auth = remote_authentication.get(task.task_id, remote_authentication.get("shared"))
        remote_auth_ok = _preflight_authentication_confirmed(auth)
        registry = task_registry_probe(task, dependency_plan, allow_remote=remote_auth_ok)
        if registry["status"] not in {"reachable", "local_available"}:
            errors.append("源镜像预检: {}".format(registry["status"]))
        closure = dockerfile_dependency_preflight(task, dependency_plan) if not invalid_context else {"mode": "unknown", "base_images": [], "network_sensitive_lines": [], "inspected": [], "errors": []}
        errors.extend(closure["errors"])
        local_closure = local_builder_image_closure(task, dependency_plan, closure)
        errors.extend(local_closure["errors"])
        verified_local = {image["reference"] for image in local_closure["images"]}
        for inspected_image in closure.get("inspected", []):
            if inspected_image.get("result") == "pending_verification":
                inspected_image["result"] = "local_available" if inspected_image["reference"] in verified_local else "local_closure_unverified"
        task_buildkit = buildkit_runtime_probe(dependency_plan, task, allow_remote=remote_auth_ok)
        if len(task_results) == 0:
            buildkit_runtime = task_buildkit
        if task_buildkit["status"] not in {"local_available", "remote_reachable"}:
            errors.append("BuildKit 运行镜像预检: {}".format(task_buildkit["status"]))
        test_result = _preflight_test_requirements(task, settings, dependency_plan)
        errors.extend(test_result["errors"])
        for entry in dependency_entries_for_task(dependency_plan, task):
            kind = entry.get("dependency")
            candidates = dependency_candidates(entry)
            selected = candidates[0]
            if kind == "source_image":
                if not isinstance(registry.get("selected"), dict):
                    continue
                selected = registry["selected"]
                if registry["status"] == "local_available":
                    continue
            elif kind == "buildkit_runtime":
                if not isinstance(task_buildkit.get("selected"), dict):
                    continue
                selected = task_buildkit["selected"]
                if task_buildkit["status"] == "local_available":
                    continue
            elif kind in {"base_image", "build_image", "test_image", "test_service_image"}:
                inspected = closure.get("inspected", []) if kind in {"base_image", "build_image"} else test_result.get("local_dependencies", [])
                prior = next((item for item in inspected if item.get("reference") == selected["reference"]), None)
                if prior is not None:
                    status = prior.get("result", prior.get("status"))
                else:
                    code, output = command_output(["docker", "image", "inspect", selected["reference"]], timeout=15)
                    status = "local_available" if code == 0 else _docker_failure_status(output, "local_closure_missing" if selected["source"] == "local" else "will_fetch_remotely")
                if status in {"local_available", "local_closure_unverified"}:
                    continue
                if status != "will_fetch_remotely":
                    if prior is None and kind not in test_types:
                        errors.append("本地构建镜像不可用: {} ({})".format(redact_text(selected["reference"]), status))
                    continue
            if selected["source"] != "remote":
                if kind not in image_types and kind not in test_types:
                    try:
                        local_path = Path(selected["reference"]).expanduser()
                        is_directory = local_path.is_dir()
                        validate_task_input_path(selected["reference"], "本地构建依赖", directory=is_directory)
                        if is_directory:
                            validate_build_context_tree(local_path)
                    except ConfigurationError as exc:
                        errors.append(str(exc))
                continue
            if kind in test_types:
                auth = {key: test_result.get(key) for key in ("auth_required", "auth_configured", "auth_method")}
            else:
                auth = remote_authentication.get(task.task_id, remote_authentication.get("shared"))
            if not _preflight_authentication_confirmed(auth):
                errors.append("远程依赖认证状态未知：请确认无需认证或已配置安全认证后再探测")
                continue
            if kind in image_types and not _declared_image_registry(entry, selected["reference"]):
                errors.append("远程镜像引用无效或与声明的 Registry 端点不一致")
                continue
            endpoint = _preflight_endpoint_for_dependency(entry, selected["reference"])
            if endpoint is None:
                errors.append("远程依赖 {} 缺少明确端点；镜像 tag 不是 Registry 端口".format(redact_text(selected["reference"])))
                continue
            try:
                _, _, normalized = _network_endpoint_parts(endpoint)
            except ValueError:
                errors.append("远程依赖端点 INVALID_ENDPOINT（不记录原始值）")
                continue
            environment = "image_pull" if kind in image_types else "test" if kind in test_types else "build"
            required[environment].add(normalized)
            if kind in image_types:
                image_references.setdefault(normalized, set()).add(selected["reference"])
            # network=none 与真实远程构建/测试依赖冲突，不尝试解析或连接该端点。
            if network_modes.get(environment) != "none":
                endpoint_inputs.setdefault(normalized, endpoint)
                required["host"].add(normalized)
        for raw in explicit_endpoints:
            # 兼容旧字符串配置：仅当它属于实际远程端点时生效；其他配置不会触发探测。
            if isinstance(raw, str):
                try:
                    normalized = _network_endpoint_parts(raw)[2]
                except ValueError:
                    continue
                if normalized not in required["host"]:
                    continue
            elif isinstance(raw, dict):
                if raw.get("required") is False:
                    continue
                scope, source = raw.get("task_id"), raw.get("source", "remote")
                if raw.get("required") is not True or scope not in task_ids | {"shared"} or source not in {"local", "remote"}:
                    errors.append("显式端点必须声明 required、有效 task_id 和 local/remote 来源")
                    continue
                if scope not in {task.task_id, "shared"} or source == "local":
                    continue
                endpoint = raw.get("endpoint")
                environment = raw.get("environment")
                if environment not in required:
                    errors.append("显式必需网络端点必须声明 host/image_pull/build/test 环境")
                    continue
                auth = ({key: test_result.get(key) for key in ("auth_required", "auth_configured", "auth_method")} if environment == "test" else remote_authentication.get(task.task_id, remote_authentication.get("shared")))
                if not _preflight_authentication_confirmed(auth):
                    errors.append("显式必需端点认证状态未知：请确认无需认证或已配置安全认证后再探测")
                    continue
                try:
                    normalized = _network_endpoint_parts(endpoint)[2]
                except ValueError:
                    errors.append("显式必需网络端点 INVALID_ENDPOINT（不记录原始值）")
                    continue
                required[environment].add(normalized)
                if network_modes.get(environment) != "none":
                    endpoint_inputs.setdefault(normalized, endpoint)
                    required["host"].add(normalized)
            else:
                errors.append("preflight.network_endpoints 项格式非法")
        task_results.append({"task_id": task.task_id, "eligible": False, "errors": errors, "warnings": warnings, "registry": registry, "buildkit_runtime": task_buildkit, "dependency_closure": closure, "local_image_closure": local_closure["status"], "local_image_evidence": local_closure["images"], "test_preflight": test_result, "validation_port_strategy": "fixed" if task.host_ports else "docker_dynamic_at_container_start", "requested_container_ports": task.host_ports or ["由任务 Agent 根据验证要求声明"]})

    network = configured_network_preflight(config, list(endpoint_inputs.values())) if endpoint_inputs else []
    for item in task_results:
        evidence = _preflight_network_evidence(settings, network, item["task_id"], all_required[item["task_id"]], all_image_references[item["task_id"]])
        item["network_evidence"] = evidence
        item["network_modes"] = {environment: network_modes[environment] if evidence[environment]["required"] else "none" for environment in ("build", "test")}
        for environment, result in evidence.items():
            if not result["ok"]:
                item["errors"].append("{} 网络证据不足或连接失败: {}".format(environment, ", ".join(part["endpoint"] + ("/" + part["reference"] if part.get("reference") else "") + "=" + part["status"] for part in result["endpoints"] if not part["ok"])))
        item["eligible"] = not item["errors"]
    cgroup = cgroup_capabilities(scheduler)
    return {
        "created_at": time.time(),
        "dependency_acquisition_plan": dependency_plan,
        "dependency_plan_fingerprint": dependency_plan_fingerprint(dependency_plan),
        "candidate_dependency_plan_fingerprint": candidate_dependency_plan_fingerprint(tasks),
        "docker": docker,
        "buildkit_runtime": buildkit_runtime,
        "resources": resources,
        "capacity": capacity,
        "blockers": global_errors,
        "network": network,
        "network_modes": network_modes,
        "network_mode_limitations": ["执行计划将使用已确认的网络模式；没有远程构建或测试依赖的环境强制使用 none。预检证据须与实际测试容器模式一致，控制器无法强制 Worker 遵守命令。", "docker-container 驱动启动时可能先尝试拉取 BuildKit 镜像，再回退 daemon 缓存；--network=none 只限制 RUN，不限制 daemon 或 BuildKit 的镜像解析。"],
        "cgroup": cgroup,
        "tasks": task_results,
        "proposed_system_changes": changes,
        "ready_for_confirmation": bool(tasks) and not global_errors and all(item["eligible"] for item in task_results) and all(item["ok"] for item in docker.values()) and not capacity["rejected_request"],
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
    """按并发预算计算 CPU、内存、磁盘安全上限；超限仅告警不拒绝，运行期由资源水位保护。

    blockers 只包含资源探测失败（CPU/内存/磁盘无法确认）；请求超过安全上限或上限为 0
    记入 warnings，按用户确认的 WORKER_COUNT 执行，运行中水位阈值暂停/取消任务兜底。
    """
    configured = scheduler.get("WORKER_COUNT")
    if configured is not None and (type(configured) is not int or configured < 1):
        raise ConfigurationError("WORKER_COUNT 必须是正整数")

    def budget(name: str, default: int) -> int:
        value = scheduler.get(name, default)
        if type(value) is not int or value < 1:
            raise ConfigurationError("{} 必须是正整数".format(name))
        return value

    cpu_per_task = budget("TASK_CPU_LIMIT", DEFAULT_TASK_CPU)
    memory_per_task = budget("TASK_MEMORY_LIMIT_MB", DEFAULT_TASK_MEMORY_MB)
    disk_per_task = max(10240, budget("TASK_DISK_LIMIT_MB", DEFAULT_TASK_DISK_MB))
    reserved_disk = max(10240, budget("PAUSE_DISK_FREE_MB", DEFAULT_TASK_DISK_MB), budget("HARD_DISK_FREE_MB", 10240))
    reserved_memory_threshold = max(budget("PAUSE_MEMORY_AVAILABLE_MB", DEFAULT_TASK_MEMORY_MB), budget("HARD_MEMORY_AVAILABLE_MB", 4096))
    blockers = []
    warnings = []
    values = {}
    for key in ("cpu", "memory_total_mb", "memory_available_mb", "disk_free_mb"):
        value = resources.get(key)
        if type(value) is not int or value <= 0:
            blockers.append("无法确认或不足的宿主机资源: {}".format(key))
            value = 0
        values[key] = value
    reserved_cpu = max(2, math.ceil(values["cpu"] * 0.20))
    reserved_memory = max(4096, math.ceil(values["memory_total_mb"] * 0.25), reserved_memory_threshold)
    limits = {"cpu": max(0, (values["cpu"] - reserved_cpu) // cpu_per_task), "memory": max(0, (values["memory_available_mb"] - reserved_memory) // memory_per_task), "disk": max(0, (values["disk_free_mb"] - reserved_disk) // disk_per_task)}
    safe = min(limits.values())
    if safe < 1:
        warnings.append("资源安全上限为 0：按现有预算无法安全运行任务；{}，运行中由资源水位阈值暂停/取消兜底".format(("用户已确认 WORKER_COUNT=" + str(configured) + "，按确认值执行") if configured is not None else "未配置 WORKER_COUNT，默认按 1 执行"))
    requested = configured if configured is not None else max(1, safe)
    if configured is not None and configured > safe:
        warnings.append("请求 WORKER_COUNT={} 超过安全上限 {}；按用户确认值执行，运行中依据资源水位暂停/恢复派发".format(configured, safe))
    return {"requested_worker_count": configured, "safe_limit": safe, "actual_worker_count": requested, "rejected_request": bool(blockers), "limits": limits, "reserved": {"cpu": reserved_cpu, "memory_mb": reserved_memory, "disk_mb": reserved_disk}, "task_budget": {"cpu": cpu_per_task, "memory_mb": memory_per_task, "disk_mb": disk_per_task}, "blockers": blockers, "warnings": warnings}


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
    """根据退出码和日志证据分类失败原因，返回 (reason, retryable)。\n    401/403 不可重试；429/5xx/网络错误可重试。HTTP 状态码按独立数字匹配，认证失败按词级特征匹配，避免日志中的端口/字节数数字或本地 "permission denied" 误判。"""
    evidence = log_tail(handle).lower()
    if REGISTRY_AUTH_EVIDENCE_PATTERN.search(evidence):
        return "REGISTRY_UNAUTHORIZED", False
    if any(pattern in evidence for pattern in RETRYABLE_PATTERNS) or RETRYABLE_HTTP_STATUS_PATTERN.search(evidence):
        return "TRANSIENT_EXTERNAL_SERVICE", True
    return "AGENT_EXIT_{}".format(exit_code), False


class BatchMigrationController:
    """批量迁移控制器核心类。负责统一前置门禁、Worker 调度、任务派发/回收/补位、\n    超时/取消/重试/恢复、资源监控和汇总报告生成。"""
    def __init__(self, tasks: list[SingleImageTask], config: dict[str, Any], run_dir: Path, adapter: AgentAdapter, intervention_policy: str, resume: bool, confirmation: dict[str, Any]):
        self.tasks, self.config, self.run_dir, self.adapter = tasks, config, run_dir, adapter
        self.intervention_policy, self.resume, self.confirmation = intervention_policy, resume, confirmation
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
        self.confirmed_preflight: Optional[dict[str, Any]] = None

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
        validate_network_confirmation(self.config, self.confirmation, prior_preflight)
        if self.confirmation.get("preflight_plan_confirmed") is not True:
            raise ConfigurationError("本次运行的统一前置门禁计划尚未确认；请展示 batch-preflight-plan.json 并在确认记录写入 preflight_plan_confirmed=true")
        preflight = build_batch_preflight_plan(self.tasks, self.config, self.run_dir, self.confirmation.get("dependency_acquisition_plan"), self.confirmation)
        prior_tasks = {item["task_id"]: item for item in prior_preflight.get("tasks", [])}
        if any(prior_tasks.get(item["task_id"], {}).get("network_modes") != item.get("network_modes") for item in preflight["tasks"]):
            raise ConfigurationError("实际依赖网络模式与已展示预检计划不一致；请重新执行 --preflight-only 并确认")
        if any((prior_tasks.get(item["task_id"], {}).get("local_image_closure", "NOT_REQUIRED"), prior_tasks.get(item["task_id"], {}).get("local_image_evidence", [])) != (item.get("local_image_closure", "NOT_REQUIRED"), item.get("local_image_evidence", [])) for item in preflight["tasks"]):
            raise ConfigurationError("本地镜像闭包与已展示预检证据不一致；请重新执行 --preflight-only 并确认")
        preflight["dependency_plan_fingerprint"] = plan_fingerprint
        agent = self.adapter.validate_environment()
        preflight["agent"] = dataclasses.asdict(agent)
        preflight["docker_runtime"] = docker_runtime_metrics()
        atomic_json(self.run_dir / "batch-preflight-plan.json", preflight)
        self.execute_and_recheck_authorized_changes(preflight)
        docker, capacity = preflight["docker"], preflight["capacity"]
        if not agent.available:
            raise ConfigurationError("无可用 Agent：{}。请优先安装/配置 OpenCode，或配置已验证 Agent 服务。".format(agent.evidence))
        blocked_tasks = [item["task_id"] for item in preflight["tasks"] if not item["eligible"]]
        if blocked_tasks:
            raise ConfigurationError("存在未通过统一前置门禁的任务: " + ", ".join(blocked_tasks))
        failed_docker = [name for name, item in docker.items() if not item["ok"]]
        if failed_docker:
            raise ConfigurationError("Docker/Buildx 预检失败: " + ", ".join(failed_docker))
        if capacity["rejected_request"]:
            raise ConfigurationError("宿主机资源无法确认: " + "; ".join(capacity["blockers"]))
        self.worker_limit = capacity["actual_worker_count"]
        self.confirmed_preflight = preflight
        snapshot = {"confirmation": self.confirmation, "config": self.config, "preflight": preflight, "preflight_capacity": capacity, "agent": dataclasses.asdict(agent), "created_at": time.time()}
        atomic_json(self.run_dir / "config.snapshot.json", snapshot_safe(snapshot))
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
            immutable = ("task_source", "dependency_acquisition_plan", "allow_test_skip", "build_net_ctx", "network_modes", "host_network_authorized", "BUILD_TIMEOUT_MIN", "WORKER_STALL_TIMEOUT_MIN", "MAX_RETRY", "WORKER_COUNT", "intervention_policy", "agent_preference")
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
        refreshed = build_batch_preflight_plan(self.tasks, self.config, self.run_dir, self.confirmation.get("dependency_acquisition_plan"), self.confirmation)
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
                    # Python 3.7 没有 shutil.copytree(dirs_exist_ok=)，先移除已创建的空目录再复制。
                    # 先复制到任务内临时目录、完整后原子改名，避免复制中途被杀留下半份上下文
                    # 被 --resume 以"非空即跳过"复用；上次运行残留的半成品临时目录也在此清理。
                    for stale in directory.glob("build_context.partial-*"):
                        shutil.rmtree(stale, ignore_errors=True)
                    partial = directory / "build_context.partial-{}".format(os.getpid())
                    workspace.rmdir()
                    try:
                        shutil.copytree(source, partial, symlinks=False)
                        if task.migration_mode == "image_reconstruction" and (partial / "offline_resources").exists():
                            raise ConfigurationError("镜像重构构建上下文已包含保留目录 offline_resources，不能与本任务离线提取目录安全合并")
                        os.replace(partial, workspace)
                    finally:
                        if partial.exists():
                            shutil.rmtree(partial, ignore_errors=True)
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

    def verified_local_image_closure(self, task: SingleImageTask) -> dict[str, Any]:
        """执行前重新验证闭包，并与已确认的预检证据核对，防止布局发生变化。"""
        plan = self.confirmation.get("dependency_acquisition_plan", [])
        if not task_local_image_dependencies(plan, task):
            return {"status": "NOT_REQUIRED", "images": [], "errors": []}
        closure = local_builder_image_closure(task, plan)
        if closure["errors"]:
            raise ConfigurationError("；".join(closure["errors"]))
        if not isinstance(self.confirmed_preflight, dict):
            raise ConfigurationError("本地构建镜像缺少已确认的预检证据")
        matches = [item for item in self.confirmed_preflight.get("tasks", []) if item.get("task_id") == task.task_id]
        if (len(matches) != 1 or matches[0].get("eligible") is not True
                or matches[0].get("local_image_closure") != closure["status"]
                or matches[0].get("local_image_evidence") != closure["images"]):
            raise ConfigurationError("LOCAL_IMAGE_CLOSURE_UNVERIFIED：本地镜像闭包与已确认的预检证据不一致，请重新预检")
        return closure

    def create_task_builder(self, task: SingleImageTask) -> dict[str, Any]:
        if not task.builder_name:
            raise ConfigurationError("任务尚未准备 BuildKit builder 名称")
        local_closure = self.verified_local_image_closure(task)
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
        evidence = {"builder": task.builder_name, "lifecycle": lifecycle, "requested_limits": requested, "buildkit_runtime": probe, "local_image_closure": local_closure, "existing_inspect_returncode": existing_code, "existing_inspect_output": redact_text(existing_output[-1000:]), "prior_actual_resources": prior_actual, "rebuild": rebuild_evidence, "command": redact(command) if 'command' in locals() else ["docker", "buildx", "use", task.builder_name], "returncode": code, "output": redact_text(output[-2000:]), "actual_resources": actual, "requested_limits_matched": actual_matches, "mismatches": actual_mismatches, "limitations": ["BuildKit docker-container driver 当前仅由控制器配置并验收 CPU/内存；memory-swap 与 pids 不存在可移植的 buildx driver-opt，保留 Docker 实际值供审计。", "Buildx 启动 docker-container 时可能先尝试拉取运行镜像，再使用本地缓存；控制器未主动 pull 不等于 daemon 不会联网。"]}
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

    def task_network_modes(self, task: SingleImageTask) -> dict[str, str]:
        configured = validate_network_confirmation(self.config, self.confirmation)
        if not isinstance(self.confirmed_preflight, dict):
            raise ConfigurationError("任务执行网络缺少已确认的预检结果")
        matches = [item for item in self.confirmed_preflight.get("tasks", []) if item.get("task_id") == task.task_id]
        if len(matches) != 1 or matches[0].get("eligible") is not True:
            raise ConfigurationError("任务未通过已确认的预检")
        modes = matches[0].get("network_modes")
        if not isinstance(modes, dict) or set(modes) != {"build", "test"} or any(modes[name] not in {configured[name], "none"} for name in configured):
            raise ConfigurationError("任务执行网络模式与预检结果不一致")
        return dict(modes)

    def build_net_ctx(self, task: SingleImageTask) -> dict[str, Any]:
        modes = self.task_network_modes(task)
        return {"build_net_mode": modes["build"], "build_net_arg": "--network=" + ("default" if modes["build"] == "bridge" else modes["build"]), "build_proxy": None, "build_no_proxy": None}

    def execution_plan(self, task: SingleImageTask) -> dict[str, Any]:
        """控制器将已确认的任务条件编译为 Worker 可直接执行的计划。"""
        if not task.builder_name:
            raise ConfigurationError("任务尚未准备 builder")
        dependencies = dependency_entries_for_task(self.confirmation.get("dependency_acquisition_plan", []), task)
        local_closure = self.verified_local_image_closure(task)
        # Buildx 需要 tag@digest 格式；以已验证的内容摘要绑定上下文，不依赖 index 标签。
        local_context_args: list[str] = []
        for image in local_closure["images"]:
            local_context_args.extend(["--build-context", "{}=oci-layout://{}:latest@{}".format(image["reference"], image["path"], image["context_digest"])])
        validation_resource_limits = self.requested_resource_limits()
        network_modes = self.task_network_modes(task)
        net_ctx = self.build_net_ctx(task)
        validation_network_args = ["--network=" + network_modes["test"], "--pull=never"]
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
            build_command.append(net_ctx["build_net_arg"])
            build_command.extend(local_context_args)
            build_command.append(str(reconstruction_context))
            return {"task_id": task.task_id, "migration_mode": task.migration_mode, "source_image": task.source_image, "target_image": task.target_image, "builder": task.builder_name, "build_context": str(reconstruction_context), "build_command": build_command, "artifact_paths": artifact_paths, "test_requirement": task.test_requirement, "dependency_acquisition_plan": dependencies, "local_image_closure": local_closure, "validation_resource_limits": validation_resource_limits, "network_modes": network_modes, "validation_network_args": validation_network_args, "build_net_ctx": net_ctx, "worker_scope": "读取并遵守项目 Skill；执行已给定计划，不得重新执行全局预检、重新选择来源或突破本任务依赖白名单。"}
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
        # 使用预检确认的网络模式，不将代理值注入命令或计划。
        build_command.append(net_ctx["build_net_arg"])
        build_command.extend(local_context_args)
        build_command.append(task.build_context_workspace)
        return {"task_id": task.task_id, "migration_mode": task.migration_mode, "source_image": task.source_image, "target_image": task.target_image, "builder": task.builder_name, "dockerfile": str(dockerfile), "artifact_paths": artifact_paths, "build_context": task.build_context_workspace, "build_command": build_command, "context_dockerfile": str(context_dockerfile), "test_requirement": task.test_requirement, "dependency_acquisition_plan": dependencies, "local_image_closure": local_closure, "validation_resource_limits": validation_resource_limits, "network_modes": network_modes, "validation_network_args": validation_network_args, "build_net_ctx": net_ctx, "worker_scope": "读取并遵守项目 Skill；执行已给定计划，不得重新执行全局预检、重新选择来源或突破本任务依赖白名单。"}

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
        validation_network_args = json.dumps(plan["validation_network_args"], ensure_ascii=False)
        dockerfiles_dir = self.task_dockerfiles_dir(task)
        values = {"task_id": task.task_id, "source_image": task.source_image, "target_image": task.target_image, "migration_mode": task.migration_mode, "dockerfile_path": task.dockerfile_path or "未提供", "build_context": plan["build_context"], "collected_data_path": task.collected_data_path or "未提供", "task_dir": str(directory), "dockerfiles_dir": str(dockerfiles_dir), "dockerfile_output_path": str(dockerfiles_dir / "Dockerfile.arm64"), "context_dockerfile_path": str(directory / "build_context" / "Dockerfile.arm64"), "source_dockerfile_path": str(Path(task.build_context_workspace) / "Dockerfile") if task.build_context_workspace and (Path(task.build_context_workspace) / "Dockerfile").is_file() else task.dockerfile_path or "未提供", "original_dockerfile_backup_path": str(dockerfiles_dir / "Dockerfile.x86_orig"), "decision_table_path": str(dockerfiles_dir / "decision_table.md"), "analysis_dir": str(directory / "analysis"), "validation_dir": str(directory / "validation"), "build_context_dir": plan["build_context"], "copied_build_context_dir": str(directory / "build_context"), "offline_resources_dir": str(directory / "build_context" / "offline_resources"), "report_path": str(self.task_report_path(task)), "task_execution_status_path": str(directory / TASK_EXECUTION_STATUS_FILE), "external_service_retry_evidence_path": str(directory / EXTERNAL_SERVICE_RETRY_EVIDENCE_FILE), "execution_plan_path": str(plan_path), "build_command": build_command_text, "system_change_policy": system_change_policy, "network_policy": json.dumps(plan["dependency_acquisition_plan"], ensure_ascii=False), "builder_name": task.builder_name or "未提供", "validation_ports": port_policy, "validation_resource_limits": json.dumps(plan["validation_resource_limits"], ensure_ascii=False), "validation_network_args": validation_network_args, "build_net_ctx": net_ctx_text, "custom_prompt_injection": custom_injection}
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
        completed = False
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
                time.sleep(float(self.scheduler.get("POLL_INTERVAL_SEC", 10)))
            completed = True
        finally:
            try:
                try:
                    if self.running:
                        # 先终止仍在运行的 Worker，再清理 cgroup；顺序颠倒会让孤儿 Agent 脱离资源限制
                        self.terminate_running_workers("controller_exit_termination")
                    # 清理所有残留 cgroup 目录，确保异常退出不泄漏
                    cgroup_results = cgroup_cleanup_all(self.scheduler)
                    if cgroup_results:
                        append_jsonl(self.run_dir / "logs" / "controller.log", {"event": "cgroup_cleanup", "results": cgroup_results, "timestamp": time.time()})
                finally:
                    # 异常或中断也要持久化最新状态，但不能发布最终汇总。
                    self.save_state()
                if completed and all(task.state.terminal for task in self.tasks):
                    self.write_summary()
            finally:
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
        # 指纹只用稳定的 {{.State}} 枚举（running/exited 等）；不能用 {{.Status}}：
        # "Up 5 minutes" 每分钟自然变化，会让内部死锁但容器存活的任务永远不触发 STALL_TIMEOUT
        _, containers = command_output(["docker", "ps", "--filter", "label=image-migration.task_id={}".format(task.task_id), "--format", "{{.ID}} {{.State}}"], timeout=10)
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

    def terminate_running_workers(self, event: str) -> None:
        """异常/中断退出时终止仍在运行的 Worker 并记录证据。

        必须在 cgroup 清理之前调用：否则 cgroup 清退逻辑会把仍存活的
        Agent 进程迁出任务 cgroup，等于主动解除其 CPU/内存/PID 限制，
        孤儿 Agent 将不受控地继续构建并写入任务目录，与 --resume 后重新
        派发的新 Agent 并发写同一目录。

        不清空 running 字典：state.json 保留中断时刻的运行句柄证据；
        恢复逻辑不消费该字典，RUNNING 任务由 restore_if_requested 重置为 PENDING。
        """
        for task_id, handle in list(self.running.items()):
            try:
                termination = self.cancel_with_evidence(handle)
                append_jsonl(self.run_dir / "logs" / "controller.log", {"event": event, "task_id": task_id, "termination": termination, "timestamp": time.time()})
            except Exception as exc:  # noqa: BLE001 — 清理路径必须逐项兜底，一个失败不得中断其余退出清理
                append_jsonl(self.run_dir / "logs" / "controller.log", {"event": event + "_failed", "task_id": task_id, "error": str(exc), "timestamp": time.time()})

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
        task.execution_outcome = state.value
        if state != TaskState.SUCCESS and retryable and task.attempts <= retry_limit:
            task.state = TaskState.RETRY_WAIT
            task.retry_at = time.time() + retry_delay_sec(task.attempts, retry_evidence(self.task_dir(task), handle))
        elif state != TaskState.SUCCESS and self.intervention_policy == "retry" and task.attempts <= retry_limit:
            task.state = TaskState.RETRY_WAIT; task.retry_at = time.time()
        elif state not in {TaskState.SUCCESS, TaskState.CANCELLED} and self.intervention_policy == "skip":
            task.state = TaskState.SKIPPED
        else:
            task.state = state if state in {TaskState.SUCCESS, TaskState.CANCELLED} or self.intervention_policy != "block" else TaskState.BLOCKED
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
        if not (report.get("project") == task.task_id and report.get("status") == "SUCCESS" and report.get("target_image") == task.target_image and report.get("build_status") == "success" and report.get("startup_status") == "ok" and report.get("platform") == "linux/arm64" and report.get("test_status") in {"pass", "waived"}):
            return False
        if report.get("test_status") == "waived" and (not self.confirmation.get("allow_test_skip") or not report.get("notes")):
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
        if not all(task.state.terminal for task in self.tasks):
            return

        def available_log_path(value: Any, task_dir: Path) -> Optional[str]:
            if not isinstance(value, str) or not value:
                return None
            path = Path(value)
            if not path.is_absolute() and not path.is_file():
                path = task_dir / path
            return str(path) if path.is_file() else None

        projects = []
        for task in self.tasks:
            task_dir = self.task_dir(task)
            result_path = task_dir / TASK_FINAL_RESULT_FILE
            # 确认时跳过或启动失败的任务可能尚无终态文件；先持久化再读取同一快照。
            if not result_path.exists() and not result_path.is_symlink():
                atomic_json(result_path, task.to_dict())
            try:
                if result_path.is_symlink() or not result_path.is_file():
                    raise ConfigurationError("任务终态文件必须是普通文件: " + redact_text(str(result_path)))
                item = json.loads(result_path.read_text(encoding="utf-8"))
                if not isinstance(item, dict) or item.get("task_id") != task.task_id or not TaskState(item.get("state")).terminal:
                    raise ConfigurationError("任务终态文件内容无效: " + redact_text(str(result_path)))
            except (OSError, UnicodeDecodeError, ValueError) as exc:
                raise ConfigurationError("无法读取任务终态文件: {} ({})".format(redact_text(str(result_path)), type(exc).__name__)) from exc
            # 从 agent-execution-handle.json 或任务级 build_reports/<task_id>.json 提取 agent session ID
            agent_session_id = None
            # 优先从任务级单项目报告读取（enrich_report_with_resource_attestation 已写入）
            try:
                report = json.loads((task_dir / "build_reports" / "{}.json".format(task.task_id)).read_text(encoding="utf-8"))
                agent_session_id = report.get("agent_session_id")
            except (OSError, json.JSONDecodeError):
                pass
            # 执行句柄提供实际日志路径；会话 ID 可回退到 stdout 日志提取。
            handle_payload = {}
            try:
                saved_handle = json.loads((task_dir / AGENT_EXECUTION_HANDLE_FILE).read_text(encoding="utf-8"))
                if isinstance(saved_handle, dict):
                    handle_payload = saved_handle
            except (OSError, json.JSONDecodeError):
                pass
            attempts = item.get("attempts", 0)
            setup_failed = str(item.get("failure_reason") or "").startswith("TASK_SETUP_FAILED:")
            stdout_path = available_log_path(handle_payload.get("stdout_path"), task_dir) if attempts and not setup_failed else None
            if not agent_session_id and stdout_path:
                agent_session_id = extract_agent_session_id_from_log(stdout_path)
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
            # 归档路径只指向已存在的工件，尝试次数来自同一个终态快照。
            if item["state"] != TaskState.SUCCESS.value:
                log_dir = task_dir / "logs"
                intervention = item.get("intervention") or {}
                evidence = intervention.get("evidence", {}) if isinstance(intervention, dict) else {}
                if not isinstance(evidence, dict):
                    evidence = {}
                logs = {}
                for name in ("stdout", "stderr"):
                    recorded_path = evidence.get(name) or (handle_payload.get(name + "_path") if attempts and not setup_failed else None)
                    if not recorded_path and attempts:
                        recorded_path = str(log_dir / "agent-attempt-{}.{}.log".format(attempts, name))
                    logs[name] = available_log_path(recorded_path, task_dir)
                item["archive"] = {
                    "manual_intervention_guide": str(task_dir / MANUAL_INTERVENTION_HANDOFF_FILE) if (task_dir / MANUAL_INTERVENTION_HANDOFF_FILE).is_file() else None,
                    "task_final_result": str(result_path),
                    "logs": logs,
                    "validation_dir": str(task_dir / "validation") if (task_dir / "validation").is_dir() else None,
                }
            projects.append(item)
        counters = {state.value: sum(project["state"] == state.value for project in projects) for state in TaskState if state.terminal}
        rollup = {
            "success": counters["SUCCESS"],
            "failed": counters["FAILED"] + counters["BLOCKED"] + counters["TIMEOUT"],
            "cancelled": counters["CANCELLED"],
            "skipped": counters["SKIPPED"],
        }
        summary_data = {"total": len(projects), "states": counters, "rollup": rollup, "projects": projects, "merged_duplicates": self.merged_duplicates, "timestamp": time.time()}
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
        for label, key in (("成功", "success"), ("失败/阻塞/超时", "failed"), ("已取消", "cancelled"), ("已跳过", "skipped")):
            lines.append("| {} | {} |".format(label, summary_data["rollup"][key]))
        lines.append("")
        lines.append("### 状态明细（已计入上述汇总）")
        lines.append("")
        lines.append("| 状态 | 数量 |")
        lines.append("|------|------|")
        for state_name, count in sorted(states.items()):
            lines.append("| {} | {} |".format(state_name, count))
        lines.append("")
        lines.append("## 逐任务详情")
        lines.append("")
        lines.append("| # | 任务ID | Agent Session | 源镜像 | 目标镜像 | 迁移方式 | 状态 | 执行结果 | 尝试次数 | 失败原因 |")
        lines.append("|---|--------|--------------|--------|----------|----------|------|----------|----------|----------|")
        for i, project in enumerate(summary_data["projects"], 1):
            task_id = project.get("task_id", "?")
            session = project.get("agent_session_id", "-") or "-"
            source = project.get("source_image", "?")
            target = project.get("target_image", "?")
            mode = project.get("migration_mode", "?")
            state = project.get("state", "?")
            outcome = project.get("execution_outcome") or "-"
            attempts = project.get("attempts", 0)
            reason = project.get("failure_reason") or "-"
            lines.append("| {} | {} | {} | {} | {} | {} | {} | {} | {} | {} |".format(i, task_id, session, source, target, mode, state, outcome, attempts, reason))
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
                        if log_path:
                            lines.append("- {} 日志: `{}`".format(log_type, log_path))
                if archive.get("validation_dir"):
                    lines.append("- 构建与验证记录目录: `{}`".format(archive["validation_dir"]))
                lines.append("")
        lines.append("---")
        lines.append("报告生成时间: {}".format(time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(summary_data["timestamp"])) if summary_data.get("timestamp") else "N/A"))
        lines.append("")
        atomic_write(self.run_dir / "build_reports" / "summary.md", "\n".join(lines))


BATCH_CONFIG_DEFAULT_FILENAME = "config/batch-migration.yaml"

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


def _raise_keyboard_interrupt(signum: int, frame: Any) -> None:
    """SIGTERM 转 KeyboardInterrupt：让 systemctl stop / kill 走 run() 的 finally 清理路径。

    不注册时 SIGTERM 默认立即终止进程，cgroup 目录、任务专属 BuildKit builder
    和运行中 Agent 会无清理地残留。SIGKILL 无法捕获，依赖 finally 兜底。
    """
    raise KeyboardInterrupt


def main() -> int:
    signal.signal(signal.SIGTERM, _raise_keyboard_interrupt)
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
        confirmation_path = args.confirmation or args.run_dir / "input" / "batch-confirmation.json"
        prior_preflight_path = args.run_dir / "batch-preflight-plan.json"
        preflight_confirmation = None
        if args.preflight_only:
            if args.confirmation:
                preflight_confirmation = load_data(confirmation_path)
                if not isinstance(preflight_confirmation, dict):
                    raise ConfigurationError("预检输入确认记录必须是 JSON 对象")
                reject_proxy_values(preflight_confirmation)
            explicit_plan = preflight_confirmation.get("dependency_acquisition_plan") if preflight_confirmation else None
            expected_plan = build_expected_dependency_plan(tasks, explicit_plan)
        elif prior_preflight_path.is_file():
            prior_plan = load_data(prior_preflight_path)
            plan_entries = prior_plan.get("dependency_acquisition_plan") if isinstance(prior_plan, dict) else None
            if plan_entries is not None:
                expected_plan = build_expected_dependency_plan(tasks, plan_entries)
                saved_candidate_fingerprint = prior_plan.get("candidate_dependency_plan_fingerprint")
                current_candidate_fingerprint = candidate_dependency_plan_fingerprint(tasks)
                if saved_candidate_fingerprint is not None and saved_candidate_fingerprint != current_candidate_fingerprint:
                    raise ConfigurationError("候选任务依赖计划已变化；请重新执行 --preflight-only")
                if saved_candidate_fingerprint is None and candidate_dependency_entries(tasks):
                    raise ConfigurationError("旧预检计划未记录候选依赖指纹；请重新执行 --preflight-only")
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
            plan = build_batch_preflight_plan(tasks, config, args.run_dir, expected_plan["dependency_acquisition_plan"], preflight_confirmation)
            plan["dependency_plan_fingerprint"] = expected_plan["dependency_plan_fingerprint"]
            atomic_json(args.run_dir / "batch-preflight-plan.json", plan)
            print(args.run_dir / "batch-preflight-plan.json")
            return 0 if plan["ready_for_confirmation"] else 2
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
        controller = BatchMigrationController(tasks, config, args.run_dir, adapter, intervention_policy, args.resume, confirmation)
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
