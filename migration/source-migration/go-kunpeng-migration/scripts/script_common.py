"""Go 鲲鹏迁移脚本共享基础工具库（纯标准库，无命令行入口，Python 3.9+）。

集中维护多个脚本复用的确定性基础能力：JSON 容错读写、原子落盘、时间戳与 slug、
文件哈希、Go 版本与构建标签头注释解析、整字 ABI 核对、汇编 TEXT 符号提取、SVE VL 选择解析、
可执行文件查找、进程组超时控制与 Clang 向量化诊断解析，以及内置 `plan9-analysis` 分析器的定位。
"""

from __future__ import annotations

import contextlib
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple, Union
from urllib.parse import urlsplit

# ponytail: 逃出进程组的孙进程最多再等 KILL_GRACE_SEC，其输出被丢弃；需要完整输出时改为写临时文件再读回。
KILL_GRACE_SEC = 5

_ANALYZER_SCRIPT_FILES = (
    "plan9_api.py",
    "plan9_analyzer.py",
    "analyzer_common.py",
    "plan9-cfg/analysis_report.py",
    "plan9-cfg/go.mod",
)
_ANALYZER_ASSET_FILES = (
    "instructions/amd64.json",
    "architecture/amd64.json",
)

ROUTE_TOOLS_DEFAULT = (
    Path(__file__).resolve().parent.parent / "environment-prepare" / "assets" / "route-tools.json"
)
TOOL_SOURCES_DEFAULT = (
    Path(__file__).resolve().parent.parent / "environment-prepare" / "assets" / "tool-sources.json"
)
SHARED_GOMODCACHE_DEFAULT = Path("/opt/kunpeng-migration/cache/gomodcache")
MANIFEST_DEFAULT = Path("/opt/kunpeng-migration/manifest.json")

_GO_MODULE_ENV_DEFAULTS = {
    "cache_root_default": "/opt/kunpeng-migration/cache/gomodcache",
    "probe_timeout_sec": 3,
    "probe_candidates": [
        {
            "id": "domestic_mirror",
            "probe_url": "https://goproxy.cn/",
            "goproxy": "https://goproxy.cn|https://mirrors.aliyun.com/goproxy/|https://goproxy.io|direct",
            "gosumdb": "sum.golang.google.cn",
        },
        {
            "id": "official",
            "probe_url": "https://proxy.golang.org/",
            "goproxy": "https://proxy.golang.org,direct",
            "gosumdb": "sum.golang.org",
        },
    ],
    "default_official_goproxies": [
        "",
        "https://proxy.golang.org,direct",
        "https://proxy.golang.org|direct",
    ],
}
_AUTH_ERROR_PATTERNS = (
    r"permission denied\s*\(publickey\)",
    r"403\s+forbidden",
    r"could not read username",
    r"authentication failed",
    r"repository not found",
    r"host key verification failed",
    r"terminal prompts disabled",
)
_NETWORK_ERROR_PATTERNS = (
    r"dial tcp",
    r"i/o timeout",
    r"tls handshake timeout",
    r"client\.timeout exceeded",
    r"connection timed out",
    r"no route to host",
    r"temporary failure in name resolution",
)
_NETWORK_CONTEXT_RE = re.compile(
    r"connection|timed?\s*out|refused|reset|unreachable|\beof\b|no such host|dial tcp|read tcp|network",
    re.IGNORECASE,
)
_GO_FETCH_RE = re.compile(r"go:\s*(downloading|finding|verifying|reading)", re.IGNORECASE)

_GO_SEMVER_RE = re.compile(r"(?:go)?(\d+)\.(\d+)(?:\.(\d+))?")
_BUILD_TAG_RE = re.compile(r"^//(?:go:build|\s*\+build)\s+")
_LEGACY_BUILD_TAG_RE = re.compile(r"^//\s*\+build\s+")
_C_STYLE_TOKEN_RE = re.compile(
    r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|//[^\n]*|/\*[\s\S]*?(?:\*/|\Z)'
)
_TEXT_SYM_RE = re.compile(r"(?m)^[ \t]*TEXT[ \t]+([^\s(;]+)")
_VEC_REMARK_RE = re.compile(
    r"^(?P<file>[^:\n]+):(?P<line>\d+):(?P<col>\d+):\s*remark:\s*(?P<msg>.+?)\s*"
    r"\[-Rpass(?P<kind>|-missed|-analysis)=loop-vectorize\]\s*$"
)


def plan9_analyzer_root() -> Path:
    """定位 Skill 内置的 `scripts/plan9-analysis` 分析器目录。

    同时校验脚本目录与 `assets/plan9-analysis/` 核心规则文件完整；缺失时抛错，调用方不得静默降级。
    """
    scripts_dir = Path(__file__).resolve().parent
    root = scripts_dir / "plan9-analysis"
    if not root.is_dir():
        raise FileNotFoundError(f"未找到内置分析器目录: {root}")
    for name in _ANALYZER_SCRIPT_FILES:
        if not (root / name).is_file():
            raise FileNotFoundError(f"内置分析器缺少脚本文件 {name}: {root}")
    assets = scripts_dir.parent / "assets" / "plan9-analysis"
    for name in _ANALYZER_ASSET_FILES:
        if not (assets / name).is_file():
            raise FileNotFoundError(f"内置分析器缺少规则资产 {name}: {assets}")
    return root


def ensure_plan9_analyzer() -> Path:
    """加载 Skill 内置分析器的公开接口。同一进程不得混用两个版本的分析器。"""
    root = plan9_analyzer_root()
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    import plan9_api

    if Path(plan9_api.__file__).resolve() != root / "plan9_api.py" or getattr(plan9_api, "API_VERSION", None) != 2:
        raise RuntimeError(f"需要内置 plan9-analysis API v2，请检查导入路径并重新启动当前命令: {root}")
    return root


def now_iso() -> str:
    """返回本地时间字符串（YYYY-MM-DD HH:MM:SS），用于状态文件与报告记录。"""
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def isolated_go_environment() -> Dict[str, str]:
    """清除宿主 Go 构建设置，保留调用方设定的 Go 运行时资源限制。"""
    runtime_limits = {"GOMAXPROCS", "GOMEMLIMIT", "GOGC"}
    return {key: value for key, value in os.environ.items()
            if not key.startswith("GO") or key in runtime_limits}


def slugify(text: str, fallback: str = "root", lower: bool = False) -> str:
    """将任意路径或标识规整为仅含字母数字与下划线的安全短标识。"""
    cleaned = re.sub(r"[^A-Za-z0-9]+", "_", text or "").strip("_")
    if lower:
        cleaned = cleaned.lower()
    return cleaned or fallback


def amd64_target_state(entry: Dict[str, Any]) -> str:
    """两端真实三态的集中定义，全部消费入口共用，不得在调用方另列判断。

    返回：
    - `"target"`：两端完整二值 amd64_active=True 且 arm64_active=False，是本轮真实
      迁移目标，不受文件名字面归属影响；
    - `"not_target"`：其余完整二值（两端都生效、纯 arm64、两端都不生效）；
    - `"unverified"`：任一字段缺失或不是布尔值（历史文档、判定中断/失败），不得充当
      迁移目标、required_targets 或 profile；其中历史名义 arch=="amd64" 的条目
      可保留为待确认候选。禁止把 None 当作 False 或 True。
    """
    if entry.get("arch_pending") is True or entry.get("constraint_verdict") == "unknown":
        return "unverified"
    amd64 = entry.get("amd64_active")
    arm64 = entry.get("arm64_active")
    if amd64 is True and arm64 is False:
        return "target"
    if type(amd64) is bool and type(arm64) is bool:
        return "not_target"
    return "unverified"


def is_amd64_recall_candidate(entry: Dict[str, Any]) -> bool:
    """unverified 条目里可保留为待确认候选的历史名义 amd64（arch 字段归属）。

    仅预检聚合的缺失/可迁移口径使用（保守召回，配 arch_pending 待确认）；台账、
    profile 与阶段 4 准入不使用。
    """
    return amd64_target_state(entry) == "unverified" and entry.get("arch") == "amd64"


def arch_filename_component(name: str, arch: str) -> bool:
    """文件名按下划线分隔后是否含完整架构分量（对 `.s` 先去掉扩展名再判断）。

    这是文件名架构匹配的唯一规则：`ctrl_amd64.s` 命中 amd64；`x_amd64foo.s` 的
    `amd64foo` 不是完整分量，按 go/build 后缀规则同样不构成架构后缀，不得凭子串判定。
    """
    stem = name[:-len(".s")] if name.endswith(".s") else name
    return arch in stem.split("_")


def hash_file_sha256(path: Path) -> str:
    """分块计算文件内容的 SHA-256 十六进制摘要，避免大文件一次性占满内存。"""
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


# ---- Sonic Native 产物模式决策（阶段 3 待确认项 dep_sonic_native_mode）----
# confirm、sonic-entry、gate 与 asm2arm_build.py build 共用下面的判定，规则只写这一处。
SONIC_MODE_CHOICES = ("jit", "sl", "per_entry")
# confirm 自动写入决策记录时用的备注；它不算用户写下的原因。
CONFIRM_AUTO_NOTE = "阶段 3 confirm"
SONIC_MODE_REDECIDE_HINT = (
    "先经用户确认，再运行 state_manager.py decision --id dep_sonic_native_mode "
    "--choice <jit|sl> --note <原因> 重新登记"
)


def sonic_mode_choice(decisions: Any) -> str:
    """取 dep_sonic_native_mode 的选项值（小写）；兼容 {id: 选项} 与 {id: {choice, note}} 两种结构。"""
    raw = (decisions or {}).get("dep_sonic_native_mode")
    if isinstance(raw, dict):
        raw = raw.get("choice")
    return str(raw or "").strip().lower()


def sonic_mode_note(decision_entries: Any, choice: str) -> str:
    """取例外原因：只认与当前选项对应、由 decision --note 写下的备注，confirm 自动写的备注不算原因。"""
    entry = (decision_entries or {}).get("dep_sonic_native_mode")
    if not isinstance(entry, dict) or str(entry.get("choice") or "").strip().lower() != choice:
        return ""
    note = str(entry.get("note") or "").strip()
    return "" if note == CONFIRM_AUTO_NOTE else note


def sonic_mode_decision_problem(original: str, choice: str, note: str) -> Optional[str]:
    """已登记的产物模式决策是否成立：成立返回 None，否则返回一句可直接展示的问题。

    不成立有三种：尚未确认；per_entry 用在源架构只有一种形态的工程上；与源架构原模式不同却没有写明原因。
    预检没有找到形态证据（unknown）时三个选项都可选，避免漏判把两种形态并存的工程卡死。
    """
    if choice not in SONIC_MODE_CHOICES:
        return (
            f"dep_sonic_native_mode 未确认：走 Sonic Native 路线须在阶段 3 让用户选定产物模式"
            f"（预检判定源架构原模式为 {original}），再运行 state_manager.py decision "
            "--id dep_sonic_native_mode --choice <jit|sl|per_entry>"
        )
    if choice == "per_entry":
        if original in ("mixed", "unknown"):
            return None
        return (
            f"dep_sonic_native_mode=per_entry 不适用：预检判定源架构只有 {original} 一种形态，"
            "请用户改选 jit 或 sl 后重新登记"
        )
    if original in ("JIT", "SL", "mixed") and choice.upper() != original and not note.strip():
        return f"dep_sonic_native_mode={choice} 与源架构原模式 {original} 不同，属于例外：{SONIC_MODE_REDECIDE_HINT}"
    return None


def sonic_mode_mismatch(choice: str, mode: str) -> Optional[str]:
    """入口登记或构建用的模式须与确认结果一致；per_entry 下各入口各取其模式，不比较。"""
    if choice == "per_entry" or str(mode).upper() == choice.upper():
        return None
    return (
        f"mode={mode} 与阶段 3 确认的 dep_sonic_native_mode={choice} 不一致；"
        f"确需改用另一种模式时{SONIC_MODE_REDECIDE_HINT}"
    )


def load_json_dict(path: Optional[Path]) -> Dict[str, Any]:
    """容错读取 JSON 对象文件；路径缺失、不可读、损坏或顶层非 dict 时返回空字典。"""
    if path is None:
        return {}
    p = Path(path)
    if not p.is_file():
        return {}
    try:
        doc = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return doc if isinstance(doc, dict) else {}


def confirmed_asm_context(state: Dict[str, Any], preflight: Path) -> Dict[str, Any]:
    """复核确认时与当前的完整汇编构建参数，禁止重用过期的判定。"""
    plan9 = (load_json_dict(preflight).get("project") or {}).get("plan9_asm") or {}
    context = state.get("asm_judgment_context") or {}
    if not isinstance(context, dict) or not context.get("classified") or context != plan9.get("constraint_context"):
        raise ValueError("missing or changed preflight constraint_context; rerun preflight and confirm")
    return context


def confirmed_build_go(work_dir: Path) -> Optional[str]:
    """复核迁移状态登记的启动器，未进入确认阶段的独立调用沿用宿主工具链。"""
    reports = Path(work_dir) / "reports"
    state = load_json_dict(reports / "migration_state.json")
    if not (state.get("asm_judgment_context") or {}).get("classified"):
        return None
    launcher = confirmed_asm_context(state, reports / "preflight.json").get("go_bin")
    if not launcher:
        raise ValueError("missing confirmed go_bin; rerun preflight and confirm")
    return launcher


def load_route_tools(path: Optional[Path] = None) -> Dict[str, Any]:
    """读取路线到工具映射清单 route-tools.json；缺失或损坏时返回空字典。"""
    return load_json_dict(path or ROUTE_TOOLS_DEFAULT)


def load_tool_sources(path: Optional[Path] = None) -> Dict[str, Any]:
    """读取工具源配置 tool-sources.json；缺失或损坏时返回空字典。"""
    return load_json_dict(path or TOOL_SOURCES_DEFAULT)


def load_go_module_env_config(sources_path: Optional[Path] = None) -> Dict[str, Any]:
    """读取 Go 模块环境配置并为缺失字段填充兜底值，保证调用方不必判空。"""
    raw = load_tool_sources(sources_path).get("go_module_env")
    raw = raw if isinstance(raw, dict) else {}
    probes = raw.get("probe_candidates")
    if not isinstance(probes, list) or not probes:
        probes = [dict(item) for item in _GO_MODULE_ENV_DEFAULTS["probe_candidates"]]
    official = raw.get("default_official_goproxies")
    if not isinstance(official, list) or not official:
        official = list(_GO_MODULE_ENV_DEFAULTS["default_official_goproxies"])
    timeout = raw.get("probe_timeout_sec")
    if not isinstance(timeout, (int, float)) or isinstance(timeout, bool):
        timeout = _GO_MODULE_ENV_DEFAULTS["probe_timeout_sec"]
    cache_root = raw.get("cache_root_default")
    if not isinstance(cache_root, str) or not cache_root.strip():
        cache_root = _GO_MODULE_ENV_DEFAULTS["cache_root_default"]
    return {
        "cache_root_default": cache_root,
        "probe_timeout_sec": timeout,
        "probe_candidates": probes,
        "default_official_goproxies": official,
    }


def parse_go_proxy_offline_decision(decision: Any) -> Tuple[str, str]:
    """解析阶段 3 的 env_go_proxy_offline 决策，返回 (选项头, 附带值)。

    接受迁移状态中的 dict（choice/note）或命令行字符串（如 `provide_goproxy=<URL>`）。
    附带值仅在 provide_goproxy / provide_gomodcache 两项上保留，其余返回空串。
    """
    if isinstance(decision, dict):
        head = decision.get("choice")
        note = decision.get("note")
        head = head.strip() if isinstance(head, str) else ""
        note = note.strip() if isinstance(note, str) else ""
    elif isinstance(decision, str):
        head, _, note = decision.partition("=")
        head, note = head.strip(), note.strip()
    else:
        return "", ""
    if "=" in head:
        head, _, inline = head.partition("=")
        head = head.strip()
        if not note:
            note = inline.strip()
    if head == "provide_goproxy" and note:
        return "goproxy", note
    if head == "provide_gomodcache" and note:
        return "gomodcache", note
    return head, ""


def validate_goproxy_value(value: str) -> bool:
    """校验 GOPROXY 值：每段为 direct、off 或 http(s)/file 开头的非空白地址。"""
    if not isinstance(value, str) or not value.strip():
        return False
    for part in re.split(r"[|,]", value):
        segment = part.strip()
        if not segment or any(ch.isspace() for ch in segment):
            return False
        if segment in ("direct", "off"):
            continue
        if not segment.startswith(("http://", "https://", "file://")):
            return False
    return True


def _dir_writable(path: Path) -> bool:
    """真实探测目录是否可写且可进入，只读目录不得被选中。"""
    try:
        return path.is_dir() and os.access(path, os.W_OK | os.X_OK)
    except OSError:
        return False


def _can_create_under(path: Path) -> bool:
    """最近存在祖先为目录且可写可进入时，才认为 path 可被创建。"""
    node = path
    while not node.exists():
        parent = node.parent
        if parent == node:
            return False
        node = parent
    return node.is_dir() and os.access(node, os.W_OK | os.X_OK)


def _has_any_entry(path: Path) -> bool:
    try:
        return path.is_dir() and any(path.iterdir())
    except OSError:
        return False


def _coerce_json_doc(value: Any, default_path: Path) -> Dict[str, Any]:
    """将 dict / 路径 / None 统一为 JSON 对象，None 时尝试读取默认报告路径。"""
    if isinstance(value, dict):
        return value
    if isinstance(value, (str, Path)):
        return load_json_dict(Path(value))
    return load_json_dict(default_path)


def resolve_gomodcache(
    work_dir: Union[str, Path],
    *,
    preflight: Any = None,
    state: Any = None,
    manifest_path: Optional[Union[str, Path]] = None,
    base_env: Optional[Dict[str, str]] = None,
    sources_path: Optional[Union[str, Path]] = None,
    create: bool = True,
) -> Tuple[Path, str]:
    """按 6 级优先级解析 GOMODCACHE 目录，返回 (路径, cache_source)；create=False 时保持只读。"""
    work = Path(work_dir)
    env = os.environ if base_env is None else base_env
    state_doc = _coerce_json_doc(state, work / "reports" / "migration_state.json")
    preflight_doc = _coerce_json_doc(preflight, work / "reports" / "preflight.json")

    explicit = (env.get("GOMODCACHE") or "").strip()
    if explicit:
        path = Path(explicit)
        if create and not path.is_dir():
            try:
                path.mkdir(parents=True, exist_ok=True)
            except OSError:
                pass
        return path, "env_explicit"

    decisions = state_doc.get("decisions")
    decision = parse_go_proxy_offline_decision(
        decisions.get("env_go_proxy_offline") if isinstance(decisions, dict) else None
    )
    if decision[0] == "gomodcache" and decision[1] and Path(decision[1]).is_dir():
        return Path(decision[1]), "user_decision"
    effective = ((preflight_doc.get("host") or {}).get("go_module_env") or {}).get("effective")
    if isinstance(effective, dict) and effective.get("cache_source") == "user_decision":
        chosen = effective.get("gomodcache")
        if isinstance(chosen, str) and chosen.strip() and Path(chosen).is_dir():
            return Path(chosen), "user_decision"

    offline = work / "downloads" / "gomodcache"
    pkg_mod = offline / "pkg" / "mod"
    if _has_any_entry(pkg_mod):
        return pkg_mod, "work_dir_offline"
    nested_mod = offline / "mod"
    if (nested_mod / "cache" / "download").is_dir():
        return nested_mod, "work_dir_offline"
    if offline.is_dir() and (
        (offline / "cache" / "download").is_dir()
        or any(child.is_dir() and _has_any_entry(child) for child in offline.iterdir())
    ):
        return offline, "work_dir_offline"

    manifest = Path(manifest_path) if manifest_path is not None else MANIFEST_DEFAULT
    registered = load_json_dict(manifest).get("gomodcache")
    if isinstance(registered, str) and registered.strip() and _dir_writable(Path(registered)):
        return Path(registered), "manifest_shared"

    config = load_go_module_env_config(Path(sources_path) if sources_path is not None else None)
    cache_root = Path(config.get("cache_root_default") or SHARED_GOMODCACHE_DEFAULT)
    if cache_root.is_dir():
        if _dir_writable(cache_root):
            return cache_root, "machine_shared"
    elif _can_create_under(cache_root):
        if not create:
            return cache_root, "machine_shared"
        try:
            cache_root.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        if _dir_writable(cache_root):
            return cache_root, "machine_shared"

    fallback = work / "build" / "gomodcache"
    if create:
        fallback.mkdir(parents=True, exist_ok=True)
    return fallback, "work_dir_fallback"


def _goproxy_hits_mirror(goproxy: str, mirror: str) -> bool:
    """判断 GOPROXY 链是否命中国内镜像的任一代理域名。"""
    if not mirror:
        return False
    for part in re.split(r"[|,]", mirror):
        part = part.strip()
        if not part or part in ("direct", "off"):
            continue
        host = urlsplit(part).netloc
        if host and host in goproxy:
            return True
    return False


def build_project_go_env(
    work_dir: Union[str, Path],
    *,
    preflight: Any = None,
    state: Any = None,
    goos: Optional[str] = None,
    goarch: Optional[str] = None,
    strip_goroot: bool = False,
    gocache: Optional[Union[str, Path]] = None,
    extra_env: Optional[Dict[str, str]] = None,
    manifest_path: Optional[Union[str, Path]] = None,
    sources_path: Optional[Union[str, Path]] = None,
    base_env: Optional[Dict[str, str]] = None,
    create: bool = True,
) -> Tuple[Dict[str, str], Dict[str, Any]]:
    """构造项目构建统一的 Go 环境变量与精简摘要，供所有构建/验证脚本共用。"""
    work = Path(work_dir)
    env = dict(os.environ if base_env is None else base_env)
    preflight_doc = _coerce_json_doc(preflight, work / "reports" / "preflight.json")
    state_doc = _coerce_json_doc(state, work / "reports" / "migration_state.json")
    config = load_go_module_env_config(Path(sources_path) if sources_path is not None else None)

    if strip_goroot:
        env.pop("GOROOT", None)
    if goos:
        env["GOOS"] = goos
    if goarch:
        env["GOARCH"] = goarch
    env["GOTOOLCHAIN"] = "local"
    cache_dir = Path(gocache) if gocache else work / "build" / "gocache"
    if create:
        cache_dir.mkdir(parents=True, exist_ok=True)
    env["GOCACHE"] = str(cache_dir)
    modcache, cache_source = resolve_gomodcache(
        work,
        preflight=preflight_doc,
        state=state_doc,
        manifest_path=manifest_path,
        base_env=env,
        sources_path=sources_path,
        create=create,
    )
    env["GOMODCACHE"] = str(modcache)

    candidates = config.get("probe_candidates") or []
    first = candidates[0] if candidates and isinstance(candidates[0], dict) else {}
    default_goproxy = first.get("goproxy") or _GO_MODULE_ENV_DEFAULTS["probe_candidates"][0]["goproxy"]
    default_gosumdb = first.get("gosumdb") or "sum.golang.google.cn"
    official = config.get("default_official_goproxies") or []
    effective = ((preflight_doc.get("host") or {}).get("go_module_env") or {}).get("effective")
    effective = effective if isinstance(effective, dict) else {}
    decisions = state_doc.get("decisions")
    decision = parse_go_proxy_offline_decision(
        decisions.get("env_go_proxy_offline") if isinstance(decisions, dict) else None
    )

    base_goproxy = (env.get("GOPROXY") or "").strip()
    if base_goproxy and base_goproxy not in official:
        goproxy, proxy_source = base_goproxy, "env_explicit"
    elif decision[0] == "goproxy" and decision[1]:
        goproxy, proxy_source = decision[1], "user_decision"
    elif isinstance(effective.get("goproxy"), str) and effective["goproxy"].strip():
        goproxy, proxy_source = effective["goproxy"].strip(), "preflight"
    else:
        goproxy, proxy_source = default_goproxy, "default_mirror"
    env["GOPROXY"] = goproxy
    if goproxy == "off" and cache_source in ("manifest_shared", "machine_shared", "work_dir_fallback"):
        # 离线时共享缓存可能是空的：把预检记录的宿主模块缓存当作只读文件代理，不联网，也不写入宿主缓存。
        recorded = (((preflight_doc.get("host") or {}).get("go_module_env") or {}).get("raw") or {}).get("gomodcache")
        downloads = Path(str(recorded or "")) / "cache" / "download"
        if recorded and downloads.is_dir() and downloads.resolve() != (modcache / "cache" / "download").resolve():
            env["GOPROXY"], proxy_source = f"{downloads.resolve().as_uri()},off", "host_cache"

    base_gosumdb = (env.get("GOSUMDB") or "").strip()
    if base_gosumdb and base_gosumdb != "sum.golang.org":
        gosumdb = base_gosumdb
    elif goproxy == "off":
        gosumdb = "off"
    elif (
        isinstance(effective.get("gosumdb"), str)
        and effective["gosumdb"].strip()
        and proxy_source != "user_decision"
    ):
        gosumdb = effective["gosumdb"].strip()
    elif _goproxy_hits_mirror(goproxy, first.get("goproxy") or ""):
        gosumdb = default_gosumdb
    elif proxy_source == "user_decision":
        gosumdb = base_gosumdb or "sum.golang.google.cn"
    else:
        gosumdb = base_gosumdb or "sum.golang.google.cn"
    env["GOSUMDB"] = gosumdb

    if extra_env:
        env.update({str(key): str(value) for key, value in extra_env.items()})
    meta = {
        "goproxy": env.get("GOPROXY", ""),
        "gosumdb": env.get("GOSUMDB", ""),
        "gomodcache": env.get("GOMODCACHE", ""),
        "gotoolchain": env.get("GOTOOLCHAIN", ""),
        "gocache": env.get("GOCACHE", ""),
        "cache_source": cache_source,
        "proxy_source": proxy_source,
    }
    return env, meta


def classify_go_infra_error(output: str, timed_out: bool = False) -> Optional[str]:
    """按构建输出判定基础设施故障类型：dependency_auth 优先于 network_timeout。"""
    text = output or ""
    low = text.lower()
    if any(re.search(pattern, low, re.IGNORECASE) for pattern in _AUTH_ERROR_PATTERNS):
        return "dependency_auth"
    if any(re.search(pattern, low, re.IGNORECASE) for pattern in _NETWORK_ERROR_PATTERNS):
        return "network_timeout"
    if ("proxy.golang.org" in low or "sum.golang.org" in low) and _NETWORK_CONTEXT_RE.search(low):
        return "network_timeout"
    if "context deadline exceeded" in low and (
        _GO_FETCH_RE.search(low) or "proxy" in low or "sumdb" in low
    ):
        return "network_timeout"
    if timed_out and low.strip() and (
        re.search(r"go:\s*(downloading|finding module|verifying)", low)
        or "fetching" in low
        or "dial tcp" in low
    ):
        return "network_timeout"
    return None


def atomic_write_text(path: Path, text: str, tmp_name: Optional[str] = None) -> None:
    """先写入同目录临时文件再原子替换目标文件，失败时清理临时文件避免截断原内容。"""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(tmp_name or f".{target.name}.tmp-{os.getpid()}")
    try:
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(target)
    except OSError:
        tmp.unlink(missing_ok=True)
        raise


def atomic_write_json(
    path: Path,
    doc: Any,
    tmp_name: Optional[str] = None,
    indent: int = 2,
) -> None:
    """将对象格式化为 UTF-8 JSON 后原子落盘。"""
    payload = json.dumps(doc, ensure_ascii=False, indent=indent) + "\n"
    atomic_write_text(path, payload, tmp_name=tmp_name)


# 切片传给 C 的各分量，依次为 Go 帧名称后缀、C 槽名称和相对 Go 偏移。
C_SLICE_MODES = {
    "ptr-len": (("base", "ptr", 0), ("len", "len", 8)),
    "ptr-len-cap": (("base", "ptr", 0), ("len", "len", 8), ("cap", "cap", 16)),
    "ptr-only": (("base", "ptr", 0),),
}

# Go ABI0 标量/组合类型规格：(大小, 对齐, 类别, 装载操作码, 回存操作码)
GO_SCALAR_TYPES = {
    "bool":       (1, 1, "gpr", "MOVBU", "MOVB"),
    "int8":       (1, 1, "gpr", "MOVB",  "MOVB"),
    "uint8":      (1, 1, "gpr", "MOVBU", "MOVB"),
    "byte":       (1, 1, "gpr", "MOVBU", "MOVB"),
    "int16":      (2, 2, "gpr", "MOVH",  "MOVH"),
    "uint16":     (2, 2, "gpr", "MOVHU", "MOVH"),
    "int32":      (4, 4, "gpr", "MOVW",  "MOVW"),
    "uint32":     (4, 4, "gpr", "MOVWU", "MOVW"),
    "rune":       (4, 4, "gpr", "MOVW",  "MOVW"),
    "int":        (8, 8, "gpr", "MOVD",  "MOVD"),
    "uint":       (8, 8, "gpr", "MOVD",  "MOVD"),
    "int64":      (8, 8, "gpr", "MOVD",  "MOVD"),
    "uint64":     (8, 8, "gpr", "MOVD",  "MOVD"),
    "uintptr":    (8, 8, "gpr", "MOVD",  "MOVD"),
    "float32":    (4, 4, "fpr", "FMOVS", "FMOVS"),
    "float64":    (8, 8, "fpr", "FMOVD", "FMOVD"),
}

_ARRAY_TYPE = re.compile(r"\[(\d+)\](.+)$")


def numeric_layout(text: str, aliases: Optional[Dict[str, str]] = None) -> Optional[Tuple[str, Optional[int]]]:
    """把数值类型或其定长数组展平为（基本类型，个数）；单个数值的个数为 None，不能展平时返回 None。

    `aliases` 是提取器给出的类型文本到展平布局的映射，用来解释具名类型和命名常量长度。
    """
    aliases = aliases or {}
    text, count = aliases.get(text, text), None
    while found := _ARRAY_TYPE.match(text):
        count, text = (count or 1) * int(found[1]), aliases.get(found[2], found[2])
    text = {"byte": "uint8", "rune": "int32"}.get(text, text)
    return (text, count) if text in GO_SCALAR_TYPES else None


# ABI0 中实部在前、虚部在后，分量的大小和对齐复用标量布局。
GO_COMPLEX_COMPONENTS = {"complex64": "float32", "complex128": "float64"}


def align_up(offset: int, align: int) -> int:
    """按 2 的幂次对齐字节数向上取整偏移量。"""
    return (offset + align - 1) & ~(align - 1)


def go_abi_slot(typ: str) -> Optional[Tuple[int, int]]:
    """返回当前 Go ABI0 支持的单槽大小与对齐字节数。具名复合类型仍需真实布局。

    复数不是单槽类型：输入参数按 GO_COMPLEX_COMPONENTS 拆成两个浮点分量槽。
    """
    if typ.startswith("[]") and len(typ) > 2:
        return 24, 8
    if typ == "string":
        return 16, 8
    if (typ.startswith("*") and len(typ) > 1) or typ == "unsafe.Pointer":
        return 8, 8
    if typ in GO_COMPLEX_COMPONENTS:
        size, align = GO_SCALAR_TYPES[GO_COMPLEX_COMPONENTS[typ]][:2]
        return size * 2, align
    if typ in GO_SCALAR_TYPES:
        return GO_SCALAR_TYPES[typ][:2]
    return None


def word_abi_types(view, params, results):
    """按已证明的整字布局逐槽核对 Go 声明。返回资产 ABI 类型，证据不足或声明不符时返回 None。"""
    if (not isinstance(view, dict)
            or set(view) != {"name", "underlying", "package", "parameters", "abi_params", "results"}
            or any(not isinstance(view[k], str) or not view[k].isidentifier() or view[k] == "_"
                   for k in ("name", "package"))
            or view["underlying"] not in ("uint", "uint64")
            or type(view["parameters"]) is not int or view["parameters"] != len(params) or not params
            or type(view["results"]) is not int or view["results"] not in (1, 2)
            or not isinstance(view["abi_params"], list) or len(view["abi_params"]) != len(params)):
        return None
    name, abi = view["name"], view["abi_params"]
    declared = {"uint64": name, "[]uint64": "[]" + name, "uint": "uint"}
    if (results != [name] * view["results"]
            or any(not isinstance(t, str) or declared.get(t) != p for t, p in zip(abi, params))):
        return None
    return abi, ["uint64"] * len(results)


def parse_go_semver(text: str) -> Optional[Tuple[int, int, int]]:
    """从 Go 版本字符串（如 go1.23.12、1.23 或 go version 输出）提取三段版本号。"""
    m = _GO_SEMVER_RE.search(text or "")
    if not m:
        return None
    return (int(m.group(1)), int(m.group(2)), int(m.group(3) or 0))


def parse_go_ver_pair(text: str) -> Optional[Tuple[int, int]]:
    """从 Go 版本字符串提取 (major, minor) 二元组。"""
    sv = parse_go_semver(text)
    return (sv[0], sv[1]) if sv else None


def go_version_satisfies(required: str, installed: str) -> bool:
    """判断已安装 Go 是否满足要求；任一侧无法解析时按满足处理（保守放行）。"""
    need, got = parse_go_semver(required), parse_go_semver(installed)
    return not need or not got or got >= need


def _go_mod_directives(project_or_build: Any) -> List[Dict[str, Any]]:
    """返回参与版本判定的 go.mod：根 go.mod 声明了 go 行时只看它，否则看全部模块。"""
    if not isinstance(project_or_build, dict):
        return []
    build_sys = project_or_build.get("build_system") if "build_system" in project_or_build else project_or_build
    build_sys = build_sys if isinstance(build_sys, dict) else {}
    root = build_sys.get("go_mod") or {}
    if root.get("go_version"):
        return [root]
    return [root, *(build_sys.get("go_mods") or [])]


def _highest_go_version(values: Iterable[Any]) -> str:
    """返回可解析版本中最高的一个原始字符串；没有时返回空串。"""
    parsed = [(parse_go_semver(str(value or "")), str(value)) for value in values]
    return max((item for item in parsed if item[0]), default=(None, ""), key=lambda item: item[0])[1]


def required_go_version(project_or_build: Dict[str, Any]) -> str:
    """推导项目要求的最低 Go 版本：取 go 行，有 toolchain 行时不低于 1.21。

    构建固定 GOTOOLCHAIN=local，此时 Go 只强制检查 go 行，toolchain 行写的版本不构成最低要求；
    但低于 1.21 的 Go 不认识 toolchain 指令，解析 go.mod 就会失败。
    """
    mods = _go_mod_directives(project_or_build)
    floor = ["1.21"] if any(md.get("toolchain") for md in mods) else []
    return _highest_go_version([md.get("go_version") for md in mods] + floor)


def prepend_go_to_path(go_bin: str, path: str) -> str:
    """返回让裸 `go` 命令解析到 go_bin 的 PATH；go_bin 不是绝对路径或已被优先解析时原样返回。"""
    if not os.path.isabs(go_bin or "") or shutil.which("go", path=path) == go_bin:
        return path
    return os.pathsep.join(filter(None, (os.path.dirname(go_bin), path)))


def go_install_version(project_or_build: Dict[str, Any]) -> str:
    """需要安装 Go 时的目标版本：go 行与 toolchain 行中较高者，补全为三段；未声明时返回空串。"""
    mods = _go_mod_directives(project_or_build)
    best = parse_go_semver(_highest_go_version(md.get(key) for md in mods for key in ("go_version", "toolchain")))
    return ".".join(str(part) for part in best) if best else ""


def parse_sve_vl_choice(choice: str) -> Tuple[Optional[int], bool]:
    """解析用户在阶段 3 选择的 SVE VL 决策项，返回 (字节长度或 None, 是否仅用 NEON)。"""
    s = (choice or "").strip().lower()
    if not s:
        return None, False
    if s == "neon_only":
        return None, True
    m = re.fullmatch(r"(?:vl_)?(\d+)(?:b)?", s)
    if m:
        val = int(m.group(1))
        if 16 <= val <= 256 and (val % 16) == 0:
            return val, False
    return None, False


def scan_header_comments(text: str) -> Tuple[List[str], List[str]]:
    """扫描文件顶部在首个代码行之前的全部注释/空行及构建约束行。

    返回 (全部头部注释与空行列表, 块注释外的 `//go:build` / `// +build` 约束行列表)。
    """
    head_lines: List[str] = []
    tag_lines: List[str] = []
    in_block = False
    for raw in text.splitlines():
        s = raw.strip()
        if in_block:
            in_block = "*/" not in s
            head_lines.append(raw)
            continue
        if s.startswith("/*"):
            in_block = "*/" not in s
            head_lines.append(raw)
            continue
        if not s:
            head_lines.append(raw)
            continue
        if s.startswith("//"):
            head_lines.append(raw)
            if _BUILD_TAG_RE.match(s):
                tag_lines.append(s)
            continue
        break
    # ponytail: 只按行识别块注释起止，约束与 `/*` 或 `*/` 同行时不收集（升级：按 token 解析注释）。
    return head_lines, tag_lines


def extract_build_tags(text: str) -> List[str]:
    """提取文件顶部的 `//go:build` 与 `// +build` 约束行，跳过长许可头与块注释。"""
    _, tag_lines = scan_header_comments(text)
    return tag_lines


def strip_c_style_comments(text: str, *, mask_literals: bool = False) -> str:
    """处理 C 与 Plan 9 共用的注释、字符串和字符字面量，保留行号及词法间隔。"""
    def replace(match: re.Match) -> str:
        token = match.group(0)
        if mask_literals or token.startswith(("//", "/*")):
            return " " + "\n" * token.count("\n")
        return token

    return _C_STYLE_TOKEN_RE.sub(replace, text)


def extract_text_symbols(text: str) -> List[str]:
    """按行提取直接可见的 TEXT，保留名字原文、顺序和重复项。宏与条件由提取器核验。"""
    return _TEXT_SYM_RE.findall(strip_c_style_comments(text, mask_literals=True))


def inspect_asm_header(text: str) -> Dict[str, Any]:
    """解析 Plan 9 汇编文件的头部生成器标记、双构建标签合规性与导出 TEXT 符号列表。"""
    head_lines, tag_lines = scan_header_comments(text)
    head_l = "\n".join(head_lines).lower()
    c2plan9_gen = ("code generated by c2plan9" in head_l) or ("c2plan9.py" in head_l)
    asm2arm_gen = ("code generated by asm2arm" in head_l) or ("asm2arm_tool" in head_l)
    avo_gen = (
        ("code generated by command: go run" in head_l or "generated by avo" in head_l)
        and not asm2arm_gen
        and not c2plan9_gen
    )
    has_go_build = any(t.startswith("//go:build") for t in tag_lines)
    has_legacy_build = any(_LEGACY_BUILD_TAG_RE.match(t) for t in tag_lines)
    syms: List[str] = []
    for raw in extract_text_symbols(text):
        clean = raw.split("·")[-1].strip()
        if clean and clean not in syms:
            syms.append(clean)
    return {
        "c2plan9_generated": c2plan9_gen,
        "asm2arm_generated": asm2arm_gen,
        "avo_generated": avo_gen,
        "dual_tags_ok": has_go_build and has_legacy_build,
        "has_text_symbol": bool(syms),
        "text_symbols": syms,
        "head_lines": head_lines,
        "tag_lines": tag_lines,
    }


def to_legacy_build_tags(build_tags: str) -> str:
    """返回首个 // +build 之后的文本，保留后续约束行。"""
    if not isinstance(build_tags, str) or not build_tags.strip() or build_tags.splitlines() != [build_tags]:
        raise ValueError("build_tags must be a non-empty, single-line Go build constraint")
    expr = build_tags.strip()
    # 常见的单组交集不依赖 Go 工具链。复合条件必须由 Go 自己处理分组和否定。
    if re.fullmatch(r"!?[\w.]+(?:[ \t]*&&[ \t]*!?[\w.]+)*", expr, re.ASCII):
        return ",".join(tag.strip() for tag in expr.split("&&"))
    gofmt = shutil.which("gofmt")
    if not gofmt:
        raise ValueError("complex build_tags require gofmt (Go 1.17+) on PATH")
    # gofmt 只在已有旧标签时重建；解析失败时可能原样保留该行或输出 error: 注释。
    source = f"//go:build {expr}\n// +build ?\n\npackage sample\n"
    result = subprocess.run([gofmt], input=source, capture_output=True, text=True, timeout=10)
    prefix = "// +build "
    lines = [line[len(prefix):] for line in result.stdout.splitlines() if line.startswith(prefix)]
    if result.returncode or not lines or any(line == "?" or line.startswith("error:") for line in lines):
        raise ValueError(f"cannot render equivalent // +build lines for {expr!r} with {gofmt}")
    return ("\n" + prefix).join(lines)


def pick_executable(
    candidates: Iterable[Optional[str]],
    which: Optional[Callable[[str], Optional[str]]] = None,
    expanduser: bool = False,
    resolve: bool = False,
) -> Optional[str]:
    """按候选顺序返回首个可执行路径；含 `/` 的按文件路径校验，裸名经 PATH 查找。"""
    lookup = which if which is not None else shutil.which
    for cand in candidates:
        if not cand or not isinstance(cand, str):
            continue
        item = os.path.expanduser(cand) if expanduser else cand
        if "/" in item:
            if os.path.isfile(item) and os.access(item, os.X_OK):
                return str(Path(item).resolve()) if resolve else item
        else:
            found = lookup(item)
            if found:
                return str(Path(found).resolve()) if resolve else found
    return None


def _decode_stream(data: Union[str, bytes, None]) -> str:
    """将子进程输出统一转为字符串，兼容超时异常中可能携带的 bytes。"""
    if data is None:
        return ""
    if isinstance(data, bytes):
        return data.decode("utf-8", errors="replace")
    return data


def run_process_group(
    cmd: Any,
    *,
    cwd: Optional[Path] = None,
    env: Optional[Dict[str, str]] = None,
    timeout: float = 120,
    shell: bool = False,
    merge_stderr: bool = True,
    kill_grace: float = KILL_GRACE_SEC,
    address_space: int = 0,
) -> Tuple[int, str, str, bool]:
    """在独立进程组中执行命令；超时时强杀整组并按宽限期回收管道，防止孙进程挂死。

    `address_space` 大于 0 时限制每个子进程的虚拟内存字节数，失控的分配由该进程自己报错，不拖垮整机。
    """
    timed_out = False
    stderr_target = subprocess.STDOUT if merge_stderr else subprocess.PIPE
    with subprocess.Popen(
        cmd,
        shell=shell,
        cwd=str(cwd) if cwd is not None else None,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=stderr_target,
        start_new_session=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    ) as proc:
        if address_space:
            with contextlib.suppress(ImportError, AttributeError, OSError, ValueError):
                import resource

                resource.prlimit(proc.pid, resource.RLIMIT_AS, (address_space, address_space))
        try:
            out, err = proc.communicate(timeout=timeout)
            rc = proc.returncode
        except subprocess.TimeoutExpired:
            timed_out = True
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            try:
                out, err = proc.communicate(timeout=kill_grace)
            except subprocess.TimeoutExpired as exc:
                out, err = exc.output, exc.stderr
            rc = -9
    return rc, _decode_stream(out), _decode_stream(err), timed_out


def classify_vec_reason(msg: str) -> Tuple[str, str]:
    """将 Clang loop-vectorize 未向量化说明归类为原因标签与优化提示。"""
    ml = (msg or "").lower()
    if any(k in ml for k in ("array bounds", "dependent memory", "alias", "overlap", "pointer")):
        return "pointer-alias", "add __restrict__ pointers or hoist bounds checks outside the loop"
    if any(k in ml for k in ("dependent", "reorder", "carried", "reduction", "unsafe")):
        return "loop-carried-dep", "decouple loop-carried dependency or use explicit NEON/SVE intrinsics"
    if any(k in ml for k in ("control flow", "multiple exits", "switch", "not understood")):
        return "control-flow", "split early-exit tail or flatten conditional into branchless compare"
    if any(k in ml for k in ("cost", "beneficial", "width")):
        return "cost-model", "unroll, widen element accumulators, or rewrite with explicit NEON/SVE"
    return "other", "inspect loop structure or apply parameterized SIMD template/building-block"


def parse_clang_vec_remarks(diag_text: str, with_reason: bool = False) -> List[Dict[str, Any]]:
    """解析 Clang `-Rpass*=loop-vectorize` 诊断输出，按源码文件与行号去重汇总状态。"""
    by_loc: Dict[Tuple[str, int], Dict[str, Any]] = {}
    ordered_keys: List[Tuple[str, int]] = []
    for raw in (diag_text or "").splitlines():
        m = _VEC_REMARK_RE.match(raw.strip())
        if not m:
            continue
        loc = (m.group("file"), int(m.group("line")))
        kind = m.group("kind") or ""
        msg = m.group("msg").strip()
        if loc not in by_loc:
            rec: Dict[str, Any] = {
                "file": Path(loc[0]).name,
                "line": loc[1],
                "status": "vectorized" if kind == "" else "missed",
                "message": msg,
            }
            if with_reason:
                rec["reason_tag"] = "ok" if kind == "" else "other"
                rec["hint"] = ""
            by_loc[loc] = rec
            ordered_keys.append(loc)
        rec = by_loc[loc]
        if kind == "":
            rec["status"] = "vectorized"
            rec["message"] = msg
            if with_reason:
                rec["reason_tag"] = "ok"
                rec["hint"] = ""
        elif kind == "-missed":
            rec["status"] = "missed"
            if rec["message"] == "loop not vectorized" or not rec.get("analysis"):
                rec["message"] = msg
        elif kind == "-analysis":
            rec["status"] = "missed"
            rec["analysis"] = msg
            rec["message"] = msg
        if with_reason and rec["status"] == "missed":
            tag, hint = classify_vec_reason(rec.get("analysis") or rec["message"])
            rec["reason_tag"] = tag
            rec["hint"] = hint
    return [by_loc[k] for k in ordered_keys]


# 通道 C 标量还原的预言机与验证状态。运行期预言机指与同进程纯 Go 参考或原生 ARM64/纯 Go 基线构建实际对拍的对照，
# 以及输出允许不同时由标准库还原输入的 `round-trip`；包内单测与没有对照都不足以证明等价。
ORACLE_MODES = ("none", "pkg-tests-only", "round-trip", "baseline-golden", "pure-go")
RUNTIME_ORACLES = ("round-trip", "baseline-golden", "pure-go")
VERIFICATION_STATUSES = ("pending", "verified", "needs-human-signoff", "signed-off")
SIGNOFF_FIELDS = ("by", "at", "note")
SCALAR_ORACLE_FIELDS = frozenset({
    "scalar_oracle_src", "scalar_verified", "oracle_mode", "review_required", "verification_status",
    "oracle_receipt", "signoff", "function_ids",
})
SIGNOFF_ENV = "KUNPENG_MIGRATION_HUMAN_SIGNOFF"


def scalar_oracle_record(
    oracle_mode: str, verification_status: str, scalar_oracle_src: str = "",
    oracle_receipt: Optional[str] = None, signoff: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """由预言机与验证状态拼出一条标量还原记录；`scalar_verified` 与 `review_required` 由状态推出，不单独录入。"""
    if oracle_mode not in ORACLE_MODES:
        raise ValueError(f"oracle_mode must be one of {', '.join(ORACLE_MODES)}: {oracle_mode!r}")
    if verification_status not in VERIFICATION_STATUSES:
        raise ValueError(f"verification_status must be one of {', '.join(VERIFICATION_STATUSES)}: {verification_status!r}")
    return {
        "scalar_oracle_src": scalar_oracle_src, "oracle_mode": oracle_mode,
        "verification_status": verification_status,
        "scalar_verified": verification_status == "verified",
        "review_required": verification_status in ("needs-human-signoff", "signed-off"),
        "oracle_receipt": oracle_receipt, "signoff": signoff, "function_ids": [],
    }


def signoff_complete(signoff: Any) -> Optional[str]:
    """人工签收记录须有签收人、时间与说明；返回缺失项，完整时返回 None。"""
    if not isinstance(signoff, dict):
        return "human sign-off record is missing"
    missing = [field for field in SIGNOFF_FIELDS if not str(signoff.get(field) or "").strip()]
    return f"human sign-off lacks {', '.join(missing)}" if missing else None


def oracle_record_shape(record: Any) -> Optional[str]:
    """核对标量还原记录的结构与内部一致性，返回问题，合法时返回 None。

    字段须齐全且取值合法；`scalar_verified` 与 `review_required` 由状态推出，须与 `verification_status` 相符；
    `verified` 只能配运行期预言机，包单测或没有对照不能记为已验证。这里不判断记录能否放行，
    放行规则见 `oracle_record_problem`。
    """
    if not isinstance(record, dict) or set(record) - SCALAR_ORACLE_FIELDS:
        return "missing or invalid scalar oracle record"
    missing = [key for key in ("oracle_mode", "verification_status", "scalar_verified", "review_required") if key not in record]
    if missing:
        return f"scalar oracle record lacks {', '.join(missing)}"
    mode, status = record["oracle_mode"], record["verification_status"]
    if mode not in ORACLE_MODES:
        return f"oracle_mode must be one of {', '.join(ORACLE_MODES)}: {mode!r}"
    if status not in VERIFICATION_STATUSES:
        return f"verification_status must be one of {', '.join(VERIFICATION_STATUSES)}: {status!r}"
    expected = scalar_oracle_record(mode, status)
    for key in ("scalar_verified", "review_required"):
        if record[key] != expected[key]:
            return f"{key} must be {expected[key]!r} when verification_status is {status!r}"
    if status == "verified" and mode not in RUNTIME_ORACLES:
        return f"verification_status verified requires a runtime oracle ({', '.join(RUNTIME_ORACLES)}), got {mode}"
    return None


def oracle_record_problem(record: Any, signoff: Optional[Dict[str, Any]] = None) -> Optional[str]:
    """核对一条标量还原记录能否放行；返回阻断原因，放行时返回 None。

    `signoff` 是人工签收记录，由调用方从状态文件取出后传入；记录自带的 `signoff` 字段不采信，
    计划是模型写的，签收只能由 `state_manager.py signoff` 录入状态文件。规则：
    - 结构不合法（见 `oracle_record_shape`）：阻断。
    - `pending`：尚未验证，阻断。
    - `needs-human-signoff`：阻断，直到补测通过或录入人工签收。
    - `verified`：须附对拍回执，回执内容另由 `oracle_receipt_problem` 核对。
    - `signed-off`：调用方传入的人工签收记录须完整。
    正例：`oracle_mode=baseline-golden`、`verification_status=verified` 且带回执。
    反例：`oracle_mode=pkg-tests-only`、`verification_status=verified`；`signed-off` 而没有签收记录。
    """
    problem = oracle_record_shape(record)
    if problem:
        return problem
    status = record["verification_status"]
    if status == "pending":
        return "scalar.c is not verified yet (verification_status pending)"
    if status == "needs-human-signoff":
        return "needs human sign-off: verify scalar.c against a runtime oracle or record a sign-off"
    if status == "verified":
        return None if record.get("oracle_receipt") else "verification_status verified needs oracle_receipt (the differential result)"
    return signoff_complete(signoff)


def oracle_receipt_problem(
    path: Any, record: Dict[str, Any], function_ids: Iterable[str] = (), symbol: str = "", package: str = "",
) -> Optional[str]:
    """核对 `verified` 所附的对拍回执：文件可读、预言机一致、结论为通过，且覆盖该入口。

    回执由差分探针写出：`oracle_mode`、`passed`，以及 `function_id`（或 `function_ids`）或 `symbol` 与 `package`。
    入口给出函数 ID 时按函数 ID 核对归属，否则按入口符号与包目录核对。
    """
    if not path:
        return "oracle receipt not recorded"
    receipt_path = Path(str(path))
    if not receipt_path.is_file():
        return f"oracle receipt not found: {receipt_path}"
    try:
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return f"oracle receipt unreadable: {exc}"
    if not isinstance(receipt, dict):
        return "oracle receipt must be a JSON object"
    if receipt.get("oracle_mode") != record.get("oracle_mode"):
        return f"oracle receipt mode {receipt.get('oracle_mode')!r} does not match {record.get('oracle_mode')!r}"
    if receipt.get("passed") is not True:
        return "oracle receipt did not pass"
    ids = receipt.get("function_ids") or ([receipt["function_id"]] if receipt.get("function_id") else [])
    by_id = bool(function_ids) and bool(set(map(str, ids)) & set(function_ids))
    by_name = bool(symbol) and receipt.get("symbol") == symbol and (not package or receipt.get("package") in (package, None))
    return None if by_id or by_name else "oracle receipt does not cover this entry"
