#!/usr/bin/env python3
"""Agent Adapter 扩展接口。

本文件定义控制器与 Worker 执行单元之间的抽象接口和数据结构。
第三方（IDE 厂商、Agent 平台等）可实现 AgentAdapter 接口来接入批量迁移控制器，
无需修改 batch_migrate.py 本体。

实现步骤：
1. 创建 AgentAdapter 子类，实现 validate_environment / submit / poll / cancel / collect_artifacts 五个方法
2. 在配置文件 agent.adapters.<名称> 下声明 implementation
3. implementation 为 command 时使用通用 CommandAdapter，填写 command / probe_command
4. implementation 为 模块名:类名 时，模块须位于 agent.adapter_extension_dir 授权目录，类须为 AgentAdapter 子类

已提供的内置实现：
- CommandAdapter：通用本地命令实现，标准 CLI 优先使用
- OpenCodeAdapter：OpenCode CLI 封装（保留 mode/configured_command 选择），内部复用 CommandAdapter
- DevKitAIAdapter：通过 DevKitAI HTTP API (/upload → /run → /download) 执行任务

工具标识由配置键名注入，不再需要修改本文件注册适配器类。

执行策略决策流程：
- 主 Agent 在调用脚本控制器前完成优先级 1-4 的完整决策：
  1. 用户指定 CLI → 使用或安装后使用 → 调用脚本控制器
  2. 自动探测本机 CLI → 使用首个可用的 → 调用脚本控制器
  3. 无可用 CLI 但支持子 Agent → 主 Agent 自行走子 Agent 路径（不调用脚本控制器）
  4. 既无 CLI 也无子 Agent → 主 Agent 当前会话串行执行（不调用脚本控制器）
- 脚本控制器只在主 Agent 确认有可用 CLI 时才被调用，不负责策略降级决策。
"""
from __future__ import annotations

import abc
import dataclasses
import importlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error as urllib_error
import urllib.parse as urllib_parse
import urllib.request as urllib_request
from pathlib import Path
from typing import Any, Optional


@dataclasses.dataclass
class AdapterCheckResult:
    """适配器环境探测结果，由 validate_environment() 返回。"""
    available: bool  # 当前环境是否支持此适配器
    adapter_type: str  # 适配器类型标识（配置中选中的 agent.adapters 键名）
    backend: str  # 后端名称（'command'/'cli'/'configured_command'/'http_api'/'none'）
    evidence: str  # 探测证据文本，用于日志和诊断
    limitations: list[str] = dataclasses.field(default_factory=list)  # 已知限制列表


@dataclasses.dataclass
class ExecutionHandle:
    """执行单元句柄，控制器通过此结构追踪 Worker 状态。

    每次 submit() 返回一个 ExecutionHandle，一个 Worker 运行期间恰好绑定一个。
    """
    task_id: str  # 关联的镜像任务 ID（如 'mysql:8.0'）
    worker_id: int  # Worker 编号（1-based）
    adapter_type: str  # 适配器类型（配置中选中的 agent.adapters 键名）
    backend: str  # 后端名称（'command'/'cli'/'configured_command'/'http_api'）
    submitted_at: float  # 提交时刻 time.monotonic()，用于超时计算
    command_redacted: list[str]  # 脱敏后的命令参数列表
    pid: Optional[int] = None  # 本地子进程 PID
    process_group_id: Optional[int] = None  # 进程组 ID，用于整组终止
    remote_run_id: Optional[str] = None  # 远端任务 ID（DevKitAI /upload 返回）
    agent_session_id: Optional[str] = None  # Agent 会话 ID，用于产物溯源
    stdout_path: Optional[str] = None  # stdout 日志文件路径
    stderr_path: Optional[str] = None  # stderr 日志文件路径
    process: Any = dataclasses.field(default=None, repr=False, compare=False)  # 运行时进程/线程引用，不可序列化

    def to_dict(self) -> dict[str, Any]:
        """序列化为字典，供状态文件和结果汇总 JSON 写入。排除不可序列化的 process 字段。"""
        return {
            field.name: getattr(self, field.name)
            for field in dataclasses.fields(self)
            if field.name not in {"process", "agent_session_id"}
        }


class AgentAdapter(abc.ABC):
    """控制器唯一依赖的 Agent 接口；submit 一次只创建一个新执行单元。

    第三方实现此接口即可将自有 Agent 平台接入批量迁移控制器。
    每个 Worker 在运行期间只绑定一个镜像任务和一个短生命周期执行单元。

    必须实现的五个方法：
    - validate_environment：探测当前环境是否支持此适配器
    - submit：为指定任务创建执行单元
    - poll：检查执行单元是否已完成（返回 None 表示仍在运行）
    - cancel：请求取消执行单元
    - collect_artifacts：收集执行产物
    """
    agent_type: str

    def __init__(self, name: str, config: dict[str, Any]):
        """注入选中工具标识与专属配置，保证探测结果和执行记录的身份一致。

        Args:
            name: 配置 agent.adapters 下的选中键名
            config: 该键下的专属配置字典
        """
        self.agent_type = name
        self.config = dict(config or {})

    @abc.abstractmethod
    def validate_environment(self) -> AdapterCheckResult: ...

    @abc.abstractmethod
    def submit(self, task: Any, prompt_path: Path, task_dir: Path, worker_id: int) -> ExecutionHandle: ...

    @abc.abstractmethod
    def poll(self, handle: ExecutionHandle) -> Optional[int]: ...

    @abc.abstractmethod
    def cancel(self, handle: ExecutionHandle) -> dict[str, Any]: ...

    @abc.abstractmethod
    def collect_artifacts(self, handle: ExecutionHandle, task_dir: Path) -> None: ...


# ─── 内置适配器实现 ───────────────────────────────────────────────


class ConfigurationError(ValueError):
    """适配器配置错误（非法命令、实现入口非法、模块越界、服务不可达等）。"""


# 命令模板中允许的占位符集合。submit() 时将占位符替换为实际值。
# {prompt_path} → 单镜像迁移 Prompt 文件路径
# {task_dir}   → 任务隔离工作目录路径
# {task_id}    → 镜像任务标识符
VALID_COMMAND_PLACEHOLDERS = {"{prompt_path}", "{task_dir}", "{task_id}"}


def _validate_argv(argv: Any, label: str, *, allow_placeholders: bool) -> list[str]:
    """校验参数数组：非空字符串、无 Shell 控制符、无提权命令；按需校验占位符。"""
    if not isinstance(argv, list) or not argv or not all(isinstance(arg, str) and arg for arg in argv):
        raise ConfigurationError("{} 必须是非空字符串数组，禁止 Shell 命令片段".format(label))
    for arg in argv:
        # Shell 控制符注入防护：禁止换行、空字符和 Shell 运算符
        if "\n" in arg or "\x00" in arg or any(token in arg for token in (";", "&&", "||", "`", "$()")):
            raise ConfigurationError("{} 参数含 Shell 控制符".format(label))
        # 提权防护：禁止通过控制器间接执行特权提升命令
        if Path(arg).name.lower() in {"sudo", "su", "doas", "pkexec"}:
            raise ConfigurationError("禁止通过控制器执行提权命令")
        placeholders = re.findall(r"\{[^}]+\}", arg)
        if not allow_placeholders and placeholders:
            raise ConfigurationError("{} 不允许占位符".format(label))
        # 占位符白名单校验：只允许 {prompt_path}、{task_dir}、{task_id}
        for placeholder in placeholders:
            if placeholder not in VALID_COMMAND_PLACEHOLDERS:
                raise ConfigurationError("不允许的命令占位符: " + placeholder)
    return argv


def validate_command(command: Any) -> list[str]:
    """验证 Agent command 配置是否合法，防止命令注入和提权风险。

    安全校验规则：
    1. 必须是非空字符串数组（禁止 Shell 命令片段拼接）
    2. 禁止包含 Shell 控制符（;、&&、||、反引号、$()）和空字符
    3. 禁止包含提权命令（sudo、su、doas、pkexec）
    4. 占位符必须是 VALID_COMMAND_PLACEHOLDERS 中的合法值

    Args:
        command: 配置文件中的 agent.adapters.<name>.command 字段值

    Returns:
        验证通过的原命令列表

    Raises:
        ConfigurationError: 命令不合法时抛出
    """
    return _validate_argv(command, "Agent command", allow_placeholders=True)


# 脱敏正则：匹配 key=value / Bearer / URL 内嵌密码等敏感模式
_SENSITIVE_LOG_VALUE = re.compile(r"(?i)((?:token|password|secret|authorization|credential|api[_-]?key)[=:]\s*)([^\s,;]+)")
_SENSITIVE_BEARER_VALUE = re.compile(r"(?i)\b(bearer\s+)[A-Za-z0-9._~+/=-]+")
_SENSITIVE_URL_PASSWORD = re.compile(r"(?i)(\w+://[^\s:/@]+:)([^\s@/]+)(@)")


def redact_text(value: str) -> str:
    """脱敏后写入日志/证据/用户错误信息，避免凭据泄露。"""
    value = _SENSITIVE_LOG_VALUE.sub(r"\1***", value)
    value = _SENSITIVE_BEARER_VALUE.sub(r"\1***", value)
    return _SENSITIVE_URL_PASSWORD.sub(r"\1***\3", value)


def redact(values: list[str]) -> list[str]:
    """对字符串列表逐项脱敏，常用于命令参数列表。"""
    return [redact_text(v) for v in values]


def replace_command_placeholders(argument: str, mapping: dict[str, str]) -> str:
    """将命令参数中的占位符替换为实际值（Python 3.7+ dict 保序）。"""
    for name, value in mapping.items():
        argument = argument.replace(name, value)
    return argument


# ─── 通用命令适配器 ──────────────────────────────────────────────


class CommandAdapter(AgentAdapter):
    """通用本地命令适配器，标准 CLI 优先使用该实现。

    适用条件：CLI 可非交互执行任务、可接收任务 Prompt 文件、在任务私有目录执行并产生产物，
    且进程生命周期代表任务生命周期。仅支持标准输入、远端任务协议或提交后转后台的场景
    应实现专属 Adapter，不套用本实现。
    """

    def __init__(self, name: str, config: dict[str, Any], backend: str = "command"):
        """初始化命令适配器。

        Args:
            name: 配置 agent.adapters 下的选中键名，用作执行记录身份
            config: 适配器配置字典，必须包含 command
            backend: 后端标识，用于探测结果与执行句柄（默认 command）
        """
        super().__init__(name, config)
        self.backend = backend
        self.command = validate_command(config.get("command", []))  # 安全校验 + 占位符白名单
        self.executable = self.command[0]  # 可执行文件路径（命令数组首元素）
        self.probe_command = self._validate_probe_command(config.get("probe_command"))
        try:
            self.probe_timeout_sec = float(config.get("probe_timeout_sec", 10))
        except (TypeError, ValueError) as exc:
            raise ConfigurationError("probe_timeout_sec 必须为数字") from exc
        if self.probe_timeout_sec <= 0:
            raise ConfigurationError("probe_timeout_sec 必须大于 0")

    @staticmethod
    def _validate_probe_command(value: Any) -> Optional[list[str]]:
        """校验可选探测命令：参数数组、不含占位符与 Shell 控制符。"""
        if not value:
            return None
        return _validate_argv(value, "probe_command", allow_placeholders=False)

    def validate_environment(self) -> AdapterCheckResult:
        """检查可执行文件、Prompt 占位符与可选探测命令。

        未配置 probe_command 时不执行版本探测，也不因缺少 --version 支持而判定失败。
        """
        # 解析可执行文件路径：绝对路径直接使用，相对路径在 PATH 中查找
        executable = self.executable if os.path.isabs(self.executable) else shutil.which(self.executable)
        if not executable or not os.access(executable, os.X_OK):
            return AdapterCheckResult(False, self.agent_type, self.backend, "未找到可执行文件: " + self.executable)
        # 强制校验：command 必须包含 {prompt_path}，确保每个 Worker 独立注入 Prompt
        if "{prompt_path}" not in " ".join(self.command):
            return AdapterCheckResult(False, self.agent_type, self.backend, "command 未包含 {prompt_path}，无法保证单任务 Prompt")
        if not self.probe_command:
            # 文件存在且可执行只是基础可用性，不等于认证或迁移能力已验证
            return AdapterCheckResult(True, self.agent_type, self.backend, "{}: 已找到可执行文件（未配置 probe_command，未执行探测）".format(executable))
        try:
            result = subprocess.run(self.probe_command, capture_output=True, text=True, timeout=self.probe_timeout_sec)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return AdapterCheckResult(False, self.agent_type, self.backend, "探测命令异常: {}".format(exc))
        evidence = (result.stdout or result.stderr).strip()[:500]  # 截断至 500 字符防止异常输出
        if result.returncode != 0:
            return AdapterCheckResult(False, self.agent_type, self.backend, "探测命令失败: " + evidence)
        return AdapterCheckResult(True, self.agent_type, self.backend, "{}: {}".format(executable, evidence))

    def submit(self, task: Any, prompt_path: Path, task_dir: Path, worker_id: int) -> ExecutionHandle:
        """启动 CLI 子进程执行单镜像迁移任务。"""
        placeholders = {
            "{prompt_path}": str(prompt_path),
            "{task_dir}": str(task_dir),
            "{task_id}": task.task_id,
        }
        # 占位符替换：将 {prompt_path}、{task_dir}、{task_id} 替换为实际值
        arguments = [replace_command_placeholders(arg, placeholders) for arg in self.command]
        # 准备日志目录和文件路径
        logs = task_dir / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        stdout_path = logs / "agent-attempt-{}.stdout.log".format(task.attempts)  # 按尝试次数编号
        stderr_path = logs / "agent-attempt-{}.stderr.log".format(task.attempts)
        stdout = stdout_path.open("w", encoding="utf-8")
        stderr = stderr_path.open("w", encoding="utf-8")
        # 日志文件权限设为 0o600（仅 owner 可读写），防止敏感信息泄露
        os.chmod(stdout_path, 0o600)
        os.chmod(stderr_path, 0o600)
        # 启动子进程：start_new_session=True 创建独立进程组，控制器可整组终止
        process = subprocess.Popen(arguments, cwd=task_dir, stdout=stdout, stderr=stderr, text=True, start_new_session=True)
        # pid 和 process_group_id 均为子进程 PID（因 start_new_session 使其成为进程组组长）
        return ExecutionHandle(task.task_id, worker_id, self.agent_type, self.backend, time.monotonic(), redact(arguments), process.pid, process.pid, stdout_path=str(stdout_path), stderr_path=str(stderr_path), process=process)

    def poll(self, handle: ExecutionHandle) -> Optional[int]:
        """检查 CLI 子进程是否已完成。

        直接委托给 subprocess.Popen.poll()，返回 None 表示仍在运行，
        整数表示退出码。

        Args:
            handle: 执行单元句柄，process 字段持有 subprocess.Popen 引用

        Returns:
            None=仍在运行；0=正常退出；非零=异常退出
        """
        return handle.process.poll()

    def cancel(self, handle: ExecutionHandle) -> dict[str, Any]:
        """取消 CLI 子进程执行。

        本地进程组的终止由控制器通过 terminate_process_group() 执行，
        不在适配器内直接操作信号，避免竞态条件和信号处理不一致。

        Raises:
            NotImplementedError: 始终抛出，提示应通过控制器侧的 cancel_with_evidence 调用
        """
        raise NotImplementedError("CommandAdapter.cancel 需控制器侧 terminate_process_group 支持；请通过 BatchMigrationController.cancel_with_evidence 调用")

    def collect_artifacts(self, handle: ExecutionHandle, task_dir: Path) -> None:
        """收集命令执行产物。

        CLI 的产物（Dockerfile、替换文件等）直接写入 task_dir，无需额外收集步骤。
        """
        return None


# ─── OpenCode 适配器 ─────────────────────────────────────────────


class OpenCodeAdapter(AgentAdapter):
    """OpenCode CLI 适配器，保留 mode/configured_command 选择，进程管理复用 CommandAdapter。"""

    def __init__(self, name: str, config: dict[str, Any]):
        """初始化 OpenCode 适配器，根据 mode 配置加载后端候选列表。

        mode 取值：
        - 'auto'：同时加载 cli 和 configured_command 后端，自动探测选择
        - 'cli'：仅加载标准 CLI 后端
        - 'configured_command'：仅加载预配置命令后端

        Args:
            name: 配置 agent.adapters 下的选中键名
            config: 适配器配置字典，包含 mode、command、configured_command 等字段
        """
        super().__init__(name, config)
        mode = config.get("mode", "auto")
        self.backends: list[CommandAdapter] = []
        # 标准CLI后端：使用 config 中的 command 字段
        if mode in {"auto", "cli"}:
            self.backends.append(CommandAdapter(name, config, backend="cli"))
        # 预配置命令后端：使用 configured_command 字段覆盖 command，用于定制化部署
        if mode in {"auto", "configured_command"} and config.get("configured_command"):
            configured = dict(config)
            configured["command"] = config["configured_command"]
            self.backends.append(CommandAdapter(name, configured, backend="configured_command"))
        self.selected_backend: Optional[CommandAdapter] = None  # validate_environment 后绑定的选中后端

    def validate_environment(self) -> AdapterCheckResult:
        """按优先级逐一探测后端候选，绑定首个可用的后端。

        探测顺序与 self.backends 列表顺序一致（auto 模式下 cli 优先于 configured_command）。

        Returns:
            首个可用后端的 AdapterCheckResult；全部不可用时返回失败结果
        """
        checks = [backend.validate_environment() for backend in self.backends]
        # 选取首个可用的后端
        available = next((check for check in checks if check.available), None)
        if available:
            self.selected_backend = next(backend for backend in self.backends if backend.backend == available.backend)
            return available
        # 全部后端不可用，汇总所有探测证据用于诊断
        return AdapterCheckResult(False, self.agent_type, "none", "; ".join(check.evidence for check in checks) or "未配置 OpenCode 后端")

    def _backend(self) -> CommandAdapter:
        """获取已绑定的后端实例，若未绑定则触发探测。

        延迟初始化模式：控制器可能在 validate_environment 之前直接调用 submit，
        此方法确保后端已绑定。

        Returns:
            已绑定的 CommandAdapter 实例

        Raises:
            ConfigurationError: 探测后仍无可用后端时抛出
        """
        if not self.selected_backend and not self.validate_environment().available:
            raise ConfigurationError("OpenCode 不可用")
        assert self.selected_backend
        return self.selected_backend

    def submit(self, task: Any, prompt_path: Path, task_dir: Path, worker_id: int) -> ExecutionHandle:
        """委托给选中后端创建执行单元。"""
        return self._backend().submit(task, prompt_path, task_dir, worker_id)

    def poll(self, handle: ExecutionHandle) -> Optional[int]:
        """委托给选中后端检查执行状态。"""
        return self._backend().poll(handle)

    def cancel(self, handle: ExecutionHandle) -> dict[str, Any]:
        """委托给选中后端取消执行单元。"""
        return self._backend().cancel(handle)

    def collect_artifacts(self, handle: ExecutionHandle, task_dir: Path) -> None:
        """委托给选中后端收集执行产物。"""
        self._backend().collect_artifacts(handle, task_dir)


# ─── DevKitAI 适配器 ─────────────────────────────────────────────


class DevKitAIAdapter(AgentAdapter):
    """DevKitAI HTTP API 适配器。

    通过 DevKitAI 服务端的 /upload → /run → /download 三接口完成单镜像迁移：
    1. 将任务目录打包为 tar.gz 并 /upload，获取 task_id
    2. 读取单镜像迁移 Prompt，通过 /run 以 instruction 发送给远端
    3. 轮询 /run 流式结果（[本轮结束] / [等待确认] / [任务已停止]）
    4. 人工确认时暂停，等待用户批准/拒绝后继续
    5. 任务结束后 /download 下载产物到任务目录

    配置示例：
        agent:
          adapters:
            devkitai:
              implementation: agent_adapter:DevKitAIAdapter
              base_url: "http://127.0.0.1:8000"
              auth_key: ""              # 可选，Bearer token
              instruction_template: ""  # 可选，覆盖默认 instruction 模板
              run_timeout_sec: 3600     # 单次 /run 流超时（秒）
              poll_interval_sec: 2      # /run 流内轮询间隔
    """

    def __init__(self, name: str, config: dict[str, Any]):
        """初始化 DevKitAI 适配器。

        Args:
            name: 配置 agent.adapters 下的选中键名
            config: 适配器配置字典，支持以下字段：
                base_url: DevKitAI 服务地址（如 http://127.0.0.1:8000）
                auth_key: Bearer token 认证密钥（可选）
                instruction_template: 自定义 instruction 模板（可选，支持 {prompt} 和 {project_path} 占位符）
                run_timeout_sec: 单次 /run 流式请求超时秒数（默认 3600）
                poll_interval_sec: /run 流内轮询间隔秒数（默认 2）
        """
        super().__init__(name, config)
        self.base_url = config.get("base_url", "").rstrip("/")  # 去除末尾斜杠，防止拼接时出现双斜杠
        self.auth_key = config.get("auth_key", "")
        self.instruction_template = config.get("instruction_template", "")
        self.run_timeout_sec = int(config.get("run_timeout_sec", 3600))  # 默认 1 小时超时
        self.poll_interval_sec = float(config.get("poll_interval_sec", 2))  # 默认 2 秒轮询间隔
        # 运行时状态：本地 task_id → DevKitAI 远端 task_id 映射
        self._remote_tasks: dict[str, str] = {}
        # 运行时状态：本地 task_id → 远端项目路径映射
        self._project_paths: dict[str, str] = {}

    # ─── HTTP 辅助 ──────────────────────────────────────────────

    def _headers(self, extra: Optional[dict[str, str]] = None) -> dict[str, str]:
        """构建 HTTP 请求头，可选追加 Bearer 认证和额外头。

        Args:
            extra: 额外请求头字典（如上传时需要的 x-file-name）

        Returns:
            合并后的请求头字典
        """
        h = {"Content-Type": "application/json"}
        if self.auth_key:
            h["Authorization"] = "Bearer {}".format(self.auth_key)  # Bearer token 认证
        if extra:
            h.update(extra)
        return h

    def _upload(self, task_dir: Path, task_id: str) -> tuple[str, str]:
        """将任务目录打包并上传到 DevKitAI，返回 (remote_task_id, project_path)。"""
        import tarfile
        archive_name = "{}.tar.gz".format(task_id)  # 以任务 ID 命名归档文件
        archive_path = task_dir / archive_name
        # 打包任务目录为 tar.gz（排除归档自身，拒绝符号链接，防御路径穿越）
        with tarfile.open(str(archive_path), "w:gz") as tar:
            for item in task_dir.iterdir():
                if item.name == archive_name:
                    continue  # 跳过归档自身
                if item.is_symlink():
                    continue  # 安全防御：跳过符号链接，防止打包任务目录外文件
                # 安全校验：arcname 不含 .. 路径穿越，且不使用绝对路径
                arcname = item.name
                if ".." in arcname or os.path.isabs(arcname):
                    continue
                tar.add(str(item), arcname=arcname, recursive=False)
                # 如果是目录，递归添加非符号链接成员
                if item.is_dir():
                    for root, directories, files in os.walk(str(item), followlinks=False):
                        for name in directories + files:
                            full_path = os.path.join(root, name)
                            rel_path = os.path.relpath(full_path, str(task_dir))
                            if os.path.islink(full_path):
                                continue  # 跳过符号链接
                            if ".." in rel_path:
                                continue  # 跳过路径穿越
                            tar.add(full_path, arcname=rel_path)
        try:
            upload_url = "{}/upload".format(self.base_url)
            with archive_path.open("rb") as f:
                # 上传使用 multipart 或自定义头，不使用标准 JSON Content-Type
                upload_headers = {"x-file-name": archive_name}
                if self.auth_key:
                    upload_headers["Authorization"] = "Bearer {}".format(self.auth_key)
                req = urllib_request.Request(upload_url, data=f.read(), headers=upload_headers, method="POST")
                with urllib_request.urlopen(req, timeout=120) as resp:  # 上传超时 120 秒
                    result = json.loads(resp.read().decode("utf-8"))
            # 校验远端返回的响应码
            if result.get("code") != 200:
                raise ConfigurationError("DevKitAI /upload 失败: {}".format(result.get("message", "未知错误")))
            remote_task_id = result["task_id"]  # 远端分配的任务 ID
            project_path = result["project_path"]  # 远端解压后的项目路径
            return remote_task_id, project_path
        finally:
            # 无论上传成功与否，清理本地临时归档文件；兼容 Python 3.7
            try:
                archive_path.unlink()
            except FileNotFoundError:
                pass

    def _run_instruction(self, remote_task_id: str, instruction: str) -> str:
        """向 DevKitAI 发送 /run 请求，返回流式文本结果。

        流结束标记：
        - [本轮结束] — 本轮完成，可继续发 /run
        - [等待确认] — 需人工审批
        - [任务已停止] — 任务被中止
        """
        run_url = "{}/run".format(self.base_url)
        payload = json.dumps({"instruction": instruction, "task_id": remote_task_id})
        req = urllib_request.Request(run_url, data=payload.encode("utf-8"), headers=self._headers(), method="POST")
        output_parts = []
        max_output_bytes = 100 * 1024 * 1024  # /run 流式输出上限 100 MiB，防止远端无限发送耗尽内存
        total_bytes = 0
        # 流式读取 /run 响应，按 4KB 块逐块解码
        with urllib_request.urlopen(req, timeout=self.run_timeout_sec) as resp:
            for chunk in iter(lambda: resp.read(4096), b""):
                total_bytes += len(chunk)
                if total_bytes > max_output_bytes:
                    raise ConfigurationError("DevKitAI /run 输出超过 {} 字节限制".format(max_output_bytes))
                text = chunk.decode("utf-8", errors="replace")  # errors='replace' 防止非 UTF-8 字节导致解码失败
                output_parts.append(text)
        return "".join(output_parts)

    def _download_result(self, remote_task_id: str, download_path: str, target_dir: Path) -> Path:
        """从 DevKitAI 下载任务产物到本地目录。

        支持两种产物格式：
        - ZIP 压缩包（以 PK 魔数标识）：解压到 target_dir
        - 单文件：直接写入 target_dir

        Args:
            remote_task_id: DevKitAI 远端任务 ID
            download_path: 远端沙箱内产物相对路径（不含 uploads/{task_id}/ 前缀）
            target_dir: 本地下载目标目录

        Returns:
            下载后的本地路径（目录或文件）
        """
        import zipfile as _zipfile
        # 构建下载 URL，download_path 需 URL 编码（保留 / 用于路径分隔）
        download_url = "{}/download?task_id={}&download_result_path={}".format(
            self.base_url, remote_task_id, urllib_parse.quote(download_path, safe="/")
        )
        req = urllib_request.Request(download_url, headers=self._headers())
        with urllib_request.urlopen(req, timeout=300) as resp:  # 下载超时 5 分钟
            data = resp.read()
        # 根据魔数判断产物格式：ZIP 文件以 PK (0x504B) 开头
        if data[:2] == b"PK":
            zip_path = target_dir / "devkitai_result.zip"
            zip_path.write_bytes(data)
            try:
                with _zipfile.ZipFile(str(zip_path)) as zf:
                    # 安全防御：校验 ZIP 成员路径，拒绝含 .. 或绝对路径的成员（Zip Slip 攻击）
                    for member in zf.infolist():
                        member_name = member.filename
                        if member_name.startswith("/") or ".." in member_name.split("/"):
                            raise ConfigurationError("ZIP 产物含路径穿越成员: {}".format(member_name))
                    zf.extractall(str(target_dir))  # ZipFile 打开期间解压，关闭后再清理临时 ZIP
            finally:
                try:
                    zip_path.unlink()  # 清理临时 ZIP 文件；兼容 Python 3.7
                except FileNotFoundError:
                    pass
            return target_dir
        # 非压缩包，视为单文件，直接写入
        result_path = target_dir / Path(download_path).name
        result_path.write_bytes(data)
        return result_path

    # ─── AgentAdapter 接口实现 ──────────────────────────────────

    def validate_environment(self) -> AdapterCheckResult:
        """验证 DevKitAI 服务是否可达。"""
        if not self.base_url:
            return AdapterCheckResult(False, self.agent_type, "none", "未配置 DevKitAI base_url")
        # 简单连通性检查：GET / 验证服务是否可达，10 秒超时
        try:
            req = urllib_request.Request(self.base_url, method="GET")
            with urllib_request.urlopen(req, timeout=10) as resp:
                status = resp.status
        except urllib_error.URLError as exc:
            # URL 层异常（DNS 解析失败、连接拒绝等）
            return AdapterCheckResult(False, self.agent_type, "http", "DevKitAI 服务不可达 {}: {}".format(self.base_url, exc))
        except Exception as exc:
            # 其他异常（SSL 错误、重定向异常等）
            return AdapterCheckResult(False, self.agent_type, "http", "DevKitAI 连接异常: {}".format(exc))
        return AdapterCheckResult(True, self.agent_type, "http", "DevKitAI 服务可达: {} (status={})".format(self.base_url, status))

    def submit(self, task: Any, prompt_path: Path, task_dir: Path, worker_id: int) -> ExecutionHandle:
        """提交单镜像迁移任务到 DevKitAI。

        流程：
        1. 打包任务目录并 /upload
        2. 读取 Prompt 作为首条 instruction
        3. /run 发送 instruction，将流式输出写入日志
        4. 返回 ExecutionHandle，后续由 poll 继续多轮 /run
        """
        if not self.base_url:
            raise ConfigurationError("DevKitAI base_url 未配置")
        # Step 1: 打包任务目录并上传到 DevKitAI，获取远端 task_id 和项目路径
        remote_task_id, project_path = self._upload(task_dir, task.task_id)
        self._remote_tasks[task.task_id] = remote_task_id  # 保存映射，供 cancel/collect_artifacts 使用
        self._project_paths[task.task_id] = project_path
        # Step 2: 读取 Prompt 文件作为 instruction 内容
        try:
            instruction = prompt_path.read_text(encoding="utf-8")
        except OSError as exc:
            raise ConfigurationError("无法读取任务 Prompt: {}".format(exc))
        # 如果配置了 instruction_template，优先使用，将 Prompt 和 project_path 作为占位符注入
        if self.instruction_template:
            instruction = self.instruction_template.replace("{prompt}", instruction).replace("{project_path}", project_path)
        else:
            # 默认 instruction：在 Prompt 前附上 project_path，让远端识别项目位置
            instruction = "project_path={}\n\n{}".format(project_path, instruction)
        # Step 3: 准备日志文件路径
        logs_dir = task_dir / "logs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        stdout_path = logs_dir / "agent-attempt-{}.stdout.log".format(task.attempts)
        stderr_path = logs_dir / "agent-attempt-{}.stderr.log".format(task.attempts)
        # Step 4: 启动后台线程执行 /run，避免阻塞 submit（控制器需快速返回 handle 后进入 poll 循环）
        run_state = {"running": True, "exit_code": None}  # 线程间共享状态字典
        def _run_in_thread():
            """后台线程：执行 /run 指令，将流式输出写入 stdout 日志，检查结束标记。"""
            try:
                output = self._run_instruction(remote_task_id, instruction)
                stdout_path.write_text(output, encoding="utf-8")
                # 根据远端流结束标记判定退出码
                if "[任务已停止]" in output:
                    run_state["exit_code"] = 1  # 异常终止
                else:
                    run_state["exit_code"] = 0  # 正常完成
            except Exception as exc:
                stderr_path.write_text("DevKitAI /run 异常: {}".format(exc), encoding="utf-8")
                run_state["exit_code"] = 1  # 异常退出
            finally:
                run_state["running"] = False  # 标记线程已结束
        thread = threading.Thread(target=_run_in_thread, daemon=True)  # daemon=True 确保主进程退出时线程不阻塞
        thread.start()
        return ExecutionHandle(
            task_id=task.task_id,
            worker_id=worker_id,
            adapter_type=self.agent_type,
            backend="http_api",
            submitted_at=time.monotonic(),
            command_redacted=["devkitai", "/run", "--base-url", self.base_url, "--task-id", remote_task_id],
            pid=None,
            process_group_id=None,
            remote_run_id=remote_task_id,
            stdout_path=str(stdout_path),
            stderr_path=str(stderr_path),
            process=thread,  # 复用 process 字段存放 thread 引用
        )

    def poll(self, handle: ExecutionHandle) -> Optional[int]:
        """检查 DevKitAI /run 线程是否完成。"""
        if handle.process is not None and hasattr(handle.process, "is_alive"):
            if handle.process.is_alive():
                return None  # /run 线程仍在运行，尚未完成
        # 线程已结束；读取 stdout 日志判断最终状态
        if handle.stdout_path and Path(handle.stdout_path).is_file():
            try:
                output = Path(handle.stdout_path).read_text(encoding="utf-8")
                if "[任务已停止]" in output:
                    return 1  # 远端标记任务异常停止
                return 0  # 正常完成（含 [本轮结束] / [等待确认] 等）
            except OSError:
                pass  # 日志文件读取失败，可能仍在写入中
        return 1  # 无输出文件或读取失败，视为异常

    def cancel(self, handle: ExecutionHandle) -> dict[str, Any]:
        """取消 DevKitAI 任务。

        DevKitAI 当前无显式取消 API；通过 /run 发送 '[任务已停止]' 标记
        或直接中断线程来终止。
        """
        result = {"requested": True, "method": "devkitai_cancel"}
        # 检查 /run 线程状态：Python 线程无法强制终止，仅能标记请求
        if handle.process is not None and hasattr(handle.process, "is_alive"):
            if handle.process.is_alive():
                # Python thread 无法强制终止；记录请求，依赖超时自然结束
                result["note"] = "DevKitAI /run 线程仍在运行，等待自然结束或超时"
            else:
                result["note"] = "线程已结束"
        # 尝试向 DevKitAI 发送停止指令（约定远端识别此 instruction 并停止当前任务）
        remote_task_id = handle.remote_run_id
        if remote_task_id and self.base_url:
            try:
                self._run_instruction(remote_task_id, "请停止当前任务")
                result["stop_sent"] = True  # 停止指令已发送
            except Exception as exc:
                result["stop_error"] = str(exc)  # 发送失败，记录错误
        return result

    def collect_artifacts(self, handle: ExecutionHandle, task_dir: Path) -> None:
        """从 DevKitAI 下载任务产物到 task_dir。

        在任务成功完成后调用：
        1. /run 询问 download_result_path
        2. /download 下载产物
        """
        remote_task_id = handle.remote_run_id
        if not remote_task_id or not self.base_url:
            return  # 无远端任务 ID 或服务地址，跳过收集
        # 向 DevKitAI 询问可下载的产物路径
        try:
            download_info = self._run_instruction(
                remote_task_id,
                "请给出可下载的沙箱内相对路径 download_result_path（目录或单文件），不要含 uploads/{}/ 前缀".format(remote_task_id)
            )
        except Exception:
            return  # 询问失败，跳过收集
        # 启发式提取路径：从远端返回文本中找第一个非空非标记行作为产物路径
        download_path = None
        for line in download_info.strip().splitlines():
            line = line.strip()
            if line and not line.startswith("["):  # 跳过 [本轮结束] 等标记行
                download_path = line
                break
        if not download_path:
            return  # 未提取到有效路径，跳过下载
        # 执行下载：调用 /download 接口获取产物
        try:
            self._download_result(remote_task_id, download_path, task_dir)
        except Exception:
            pass  # 下载失败不阻塞任务完成状态判定


# ─── 实现加载 ────────────────────────────────────────────────────

# implementation 的两种入口：通用本地命令，或 模块名:类名 的专属实现。
IMPLEMENTATION_COMMAND = "command"
_IMPLEMENTATION_PATTERN = re.compile(r"^(?:[A-Za-z_]\w*)(?:\.[A-Za-z_]\w*)*\s*:\s*[A-Za-z_]\w*$")
BUILTIN_MODULE = Path(__file__).stem


def validate_implementation(implementation: Any, selected: str) -> str:
    """校验 implementation 形式，不导入任何模块。"""
    if implementation == IMPLEMENTATION_COMMAND:
        return implementation
    if isinstance(implementation, str) and _IMPLEMENTATION_PATTERN.match(implementation):
        return implementation
    raise ConfigurationError(
        "agent.adapters.{} 的 implementation 必须为 'command' 或 '模块名:类名'".format(selected)
    )


def validate_adapter_config(config: dict[str, Any], selected: str) -> tuple[dict[str, Any], str]:
    """校验选中工具的配置结构与实现入口，不导入未知插件。

    Returns:
        (该工具的专属配置, 已校验的 implementation)
    """
    adapters = config.get("agent", {}).get("adapters", {})
    if not isinstance(adapters, dict) or selected not in adapters:
        raise ConfigurationError("未找到 agent.adapters.{}，请补充执行配置".format(selected))
    adapter_config = adapters.get(selected) or {}
    if not isinstance(adapter_config, dict):
        raise ConfigurationError("agent.adapters.{} 必须是配置对象".format(selected))
    implementation = validate_implementation(adapter_config.get("implementation"), selected)
    return adapter_config, implementation


def _require_extension_dir(config: dict[str, Any]) -> Path:
    """返回显式授权、已存在的本地扩展目录；未授权时拒绝加载第三方模块。"""
    raw = config.get("agent", {}).get("adapter_extension_dir")
    if not raw:
        raise ConfigurationError("加载第三方 Adapter 需要配置 agent.adapter_extension_dir（授权扩展目录）")
    extension_dir = Path(str(raw)).expanduser()
    if not extension_dir.is_absolute():
        raise ConfigurationError("agent.adapter_extension_dir 必须是绝对路径")
    if not extension_dir.is_dir():
        raise ConfigurationError("agent.adapter_extension_dir 不存在或不是目录: " + str(extension_dir))
    return extension_dir.resolve()


def _resolve_module(module_name: str, config: dict[str, Any]):
    """导入内置模块或授权目录中的模块，并校验模块文件来源。"""
    if module_name in {BUILTIN_MODULE, __name__}:
        return sys.modules[__name__]
    extension_dir = _require_extension_dir(config)
    if str(extension_dir) not in sys.path:
        sys.path.insert(0, str(extension_dir))
    try:
        module = importlib.import_module(module_name)
    except Exception as exc:
        raise ConfigurationError("无法导入 Adapter 模块 {}: {}".format(module_name, exc)) from exc
    module_file = getattr(module, "__file__", None)
    if not module_file:
        raise ConfigurationError("Adapter 模块没有文件来源，拒绝加载: " + module_name)
    resolved = Path(module_file).resolve()
    try:
        resolved.relative_to(extension_dir)
    except ValueError as exc:
        raise ConfigurationError("Adapter 模块不在授权扩展目录内: {}".format(resolved)) from exc
    return module


def load_adapter_class(implementation: str, config: dict[str, Any]) -> type[AgentAdapter]:
    """按 模块名:类名 加载实现，并校验其为 AgentAdapter 子类。"""
    module_name, _, class_name = implementation.partition(":")
    module = _resolve_module(module_name.strip(), config)
    class_name = class_name.strip()
    adapter_cls = getattr(module, class_name, None)
    if adapter_cls is None:
        raise ConfigurationError("Adapter 模块 {} 中不存在类 {}".format(module_name, class_name))
    if not isinstance(adapter_cls, type) or not issubclass(adapter_cls, AgentAdapter):
        raise ConfigurationError("Adapter 类必须是 AgentAdapter 子类: {}:{}".format(module_name, class_name))
    return adapter_cls


def build_adapter(config: dict[str, Any], selected: str) -> AgentAdapter:
    """按选中名称对应的配置加载实现；不再依赖内置名称注册表。

    Args:
        config: 全局配置字典，需包含 agent.adapters 节点
        selected: agent.adapters 下的选中键名

    Returns:
        已初始化的 AgentAdapter 实例，身份与 selected 一致

    Raises:
        ConfigurationError: 配置缺失、实现入口非法、模块越界或类不符合接口时抛出
    """
    adapter_config, implementation = validate_adapter_config(config, selected)
    adapter_cls = CommandAdapter if implementation == IMPLEMENTATION_COMMAND else load_adapter_class(implementation, config)
    try:
        adapter = adapter_cls(selected, adapter_config)
    except TypeError as exc:
        raise ConfigurationError("Adapter 构造失败，构造器需接受 (name, config) 两个参数: {}".format(exc)) from exc
    if not isinstance(adapter, AgentAdapter):
        raise ConfigurationError("Adapter 实现必须继承 AgentAdapter: " + implementation)
    actual_type = getattr(adapter, "agent_type", None)
    if actual_type != selected:
        raise ConfigurationError("Adapter 实例身份与选中名称不一致: {} != {}".format(actual_type, selected))
    return adapter


def resolve_adapter(config: dict[str, Any], user_preference: Optional[str] = None) -> list[dict[str, Any]]:
    """探测配置中声明的适配器，返回结果列表供主 Agent 决策。

    控制器不调用本函数做自动选择，避免绕过已确认的工具选择。

    探测顺序：用户指定 → default_type → agent.adapters 其余键。
    每项包含 adapter_type / available / evidence / adapter（可用时）字段。

    Args:
        config: 全局配置字典，需包含 agent.adapters 节点
        user_preference: 用户指定的 Agent 类型（agent.adapters 键名），可选

    Returns:
        探测结果列表，按优先级排序
    """
    adapters = config.get("agent", {}).get("adapters", {})  # 提取适配器配置节
    if not isinstance(adapters, dict):
        adapters = {}
    # 构建探测顺序：用户指定优先 → default_type → 配置中其他适配器
    probe_order: list[str] = []
    if user_preference and user_preference not in probe_order:
        probe_order.append(user_preference)  # 优先级 1：用户指定
    default_type = config.get("agent", {}).get("default_type", "opencode")  # 读取默认适配器类型
    if default_type not in probe_order:
        probe_order.append(default_type)  # 优先级 2：默认类型
    for adapter_type in adapters:
        if adapter_type not in probe_order:
            probe_order.append(adapter_type)  # 追加配置中的其他适配器
    # 逐一探测，返回所有结果供主 Agent 决策
    results: list[dict[str, Any]] = []
    for adapter_type in probe_order:
        try:
            adapter = build_adapter(config, adapter_type)
            check = adapter.validate_environment()
            results.append({
                "adapter_type": adapter_type,
                "available": check.available,
                "evidence": check.evidence,
                "adapter": adapter if check.available else None,
            })
        except ConfigurationError as exc:
            results.append({
                "adapter_type": adapter_type,
                "available": False,
                "evidence": str(exc),
                "adapter": None,
            })
    return results

