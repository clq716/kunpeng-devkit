#!/usr/bin/env python3
"""Go 项目迁移预检扫描器：一次只读扫描产出结构化 preflight JSON。

扫描内容覆盖目标主机（CPU 特性/HWCAP/SVE 向量长度、Go/Clang/objdump/AI Migration Tool/benchstat
等工具、磁盘水位）、项目构建系统与 go.mod 约束、CGO、vendor 预编译产物、avo 与 Sonic Native
生成器识别（不编译、不运行任何探针）、Plan 9 汇编轻量元数据与粗粒度 ISA 标注、arm64 覆盖情况、
构建标签与负向回退标签（!arm64、!amd64、noasmtest/purego），并给出
lightweight | generator | perf-kernel 的推荐迁移路线。

`--stage-reports` 基于同一份扫描结果渲染阶段 1 / 阶段 2 的 markdown 产物
（环境检测报告、待确认项、切换清单、依赖分析报告）。

用法示例：
  python3 -B preflight_scan.py --project-root /path/to/project --output preflight.json --summary
  python3 -B preflight_scan.py --project-root ... --work-dir ... --tags tag1,tag2 \
      --go-version go1.23 --amd64-level 3 --cgo   # 汇编约束判定的实际构建参数
  python3 -B preflight_scan.py --project-root ... --stage-reports all --work-dir $WORK_DIR \
      --confirmed kunpeng_confirmed.md --dep-analysis reports/stage_2_analysis.json

对 PROJECT_ROOT 严格只读；仅用标准库，兼容 Python 3.9+。
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import platform
import re
import shutil
import socket
import subprocess
import sys
import time
from typing import Any, Callable, Dict, List, Optional, Set, Tuple
import urllib.error
import urllib.request

sys.dont_write_bytecode = True
_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

from script_common import ensure_plan9_analyzer  # noqa: E402

from asm2arm_build import detect_host_vl as _asm2arm_detect_vl  # noqa: E402
from asm2arm_build import resolve_toolchain as _asm2arm_resolve_tc  # noqa: E402
from go_toolchain import probe_go_version, select_compat_go  # noqa: E402
from host_tool_discovery import (  # noqa: E402
    discover_ai_migration as _discover_ai_migration,
    discover_clang as _discover_clang,
    discover_objdump as _discover_objdump,
)
from migration_workspace import EXCLUDED_DIRS, list_git_tracked_relpaths  # noqa: E402
from script_common import (  # noqa: E402
    amd64_target_state,
    arch_filename_component,
    extract_text_symbols,
    is_amd64_recall_candidate,
    isolated_go_environment,
    load_go_module_env_config,
    load_json_dict,
    load_route_tools,
    load_tool_sources,
    now_iso,
    parse_go_semver,
    parse_go_ver_pair,
    pick_executable,
    required_go_version,
    resolve_gomodcache,
    slugify,
)
from tool_registry import MANIFEST_DEFAULT  # noqa: E402
from upstream_c_sniff import UpstreamScan, classify_c_source  # noqa: E402

TOOLS_ROOT_DEFAULT = Path("/opt/kunpeng-migration/tools")
INSTALL_REPORT_NAME = "tool_install_report.json"

ISA_PATTERNS = {
    "AVX512": re.compile(r"\b(?:Z\d+|K[0-7]|VP[A-Z0-9]+Z|EVEX)\b"),
    "AVX2": re.compile(r"\b(?:Y\d+|V[A-Z]{2,}[A-Z0-9]*)\b"),
    "SSE": re.compile(r"\b(?:X\d+|MOVOU|MOVOA|MOVDQU|MOVDQA|PXOR|PAND|POR|PSHUFB|PMOVMSKB|PCMPEQ|PADD[BWDQ]|PSUB[BWDQ]|MULPS|MULPD|ADDPS|ADDPD)\b"),
    "CRC32": re.compile(r"\bCRC32[BWLQ]\b"),
    "AES_CRYPTO": re.compile(r"\b(?:AESENC|AESDEC|AESKEYGENASSIST|PCLMULQDQ|SHA1|SHA256)\b"),
    "BMI": re.compile(r"\b(?:TZCNT[LQ]|LZCNT[LQ]|POPCNT[LQ]|SHRX[LQ]|SHLX[LQ]|SARX[LQ]|BZHI[LQ]|PEXT[LQ]|PDEP[LQ]|RORX[LQ]|MULX[LQ]|ADCX[LQ]|ADOX[LQ])\b"),
    "ATOMIC_LOCK": re.compile(r"\b(?:LOCK|XCHG[BWLQ]|CMPXCHG|MFENCE|SFENCE|LFENCE)\b"),
}

FALLBACK_SUFFIXES = ("_generic.go", "_other.go", "_purego.go", "_noasm.go", "_go.go", "_ref.go")
NEGATIVE_TAGS = ("noasmtest", "noasm", "purego", "nounsafe", "appengine")

_PLAN9_API: Optional[Any] = None
_QUERY_HINT_RE: Optional[Any] = None


def _load_plan9_api() -> Any:
    """按需加载内置 plan9-analysis 公开接口：首次调用才校验分析器并导入模块，之后复用缓存。

    纯 Go 与纯 Sonic Native 项目走不到任何调用点，因此不会触发 ensure_plan9_analyzer()。
    """
    global _PLAN9_API
    if _PLAN9_API is None:
        ensure_plan9_analyzer()
        import plan9_api

        _PLAN9_API = plan9_api
    return _PLAN9_API


def _plan9_attr(name: str) -> Any:
    """取 plan9_api 的属性；模块级同名属性（调用方可 monkeypatch）优先。"""
    override = globals().get(name)
    if override is not None:
        return override
    return getattr(_load_plan9_api(), name)


def _query_hint() -> Any:
    """CPU 特性查询指令提示正则；首次访问才从 plan9_api 读取 CPU_QUERIES。仅召回候选。"""
    global _QUERY_HINT_RE
    if _QUERY_HINT_RE is None:
        queries = _plan9_attr("CPU_QUERIES")
        _QUERY_HINT_RE = re.compile(r"\b(?:" + "|".join(map(re.escape, queries)) + r")\b")
    return _QUERY_HINT_RE


def __getattr__(name: str) -> Any:
    """模块级兼容入口：plan9_api 的公开符号按需加载，导入本模块不再拉起分析器。"""
    if name in ("CPU_QUERIES", "PreparationError", "classify_constraints", "verify_file_probes"):
        return getattr(_load_plan9_api(), name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

_GO_COMMENT_OR_STR_RE = re.compile(
    r'`[^`]*`|"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|//[^\n]*|/\*[\s\S]*?\*/',
)


def _go_entry(val: Any) -> Optional[str]:
    """登记表值兼容 Go 根目录与 bin/go 两种写法，统一为展开后的启动器路径；非法值返回 None。"""
    if not isinstance(val, str) or not val:
        return None
    vp = Path(os.path.expanduser(val))
    try:
        is_dir = vp.is_dir()
    except OSError:
        is_dir = False
    return str(vp / "bin" / "go") if is_dir else str(vp)


def _check_manifest_missing_keys(manifest: Dict[str, Any]) -> List[str]:
    """列出路径不存在或当前账号无法访问的登记项，每个键只报一次。"""
    path_keys = (
        "go", "go_cpg", "go_extra", "clang", "custom_llvm_clang", "asm2arm_tool", "asm2arm_link_ld",
        "ai_migration", "benchstat", "objdump", "readelf",
    )
    missing: List[str] = []
    for k in path_keys:
        if k not in manifest:
            continue
        val = manifest.get(k)
        vals = val if isinstance(val, list) else [val]
        for item in vals:
            if isinstance(item, str) and item.strip():
                if not os.path.exists(os.path.expanduser(item.strip())):
                    if k not in missing:
                        missing.append(k)
                    break
    return missing


def classify_asm_kernel(txt: str, line_count: int, isa_tags: List[str]) -> str:
    """文本只给出计算入口的初步类型，不能据此豁免迁移。"""
    seen_labels: set = set()
    has_backward_branch = False
    for raw in txt.splitlines():
        line = raw.split("//", 1)[0].strip()
        if not line:
            continue
        m_lbl = re.match(r"^([A-Za-z_.$][A-Za-z0-9_.$]*):", line)
        if m_lbl:
            seen_labels.add(m_lbl.group(1))
            continue
        m_jmp = re.match(r"^(?:J[A-Z0-9]+|JMP|LOOP[A-Z]*)\s+([A-Za-z_.$][A-Za-z0-9_.$]*)\b", line)
        if m_jmp and m_jmp.group(1) in seen_labels:
            has_backward_branch = True
            break

    if line_count <= 60 and isa_tags == ["SCALAR"] and not has_backward_branch:
        return "runtime-stub"
    return "compute-kernel"


def _check_probe_candidates(rows, project_root, work_dir, context):
    """复核候选。只有逐入口证明成立时才能从可迁移清单移除。"""
    candidates = {row["path"]: row["text_symbols"] for row in rows
                  if row.pop("_query_hint", False) and not row["has_sibling_arm64"]
                  and amd64_target_state(row) != "unverified" and row["arm64_active"] is False}
    if not candidates:
        return
    verify_file_probes = _plan9_attr("verify_file_probes")
    results = verify_file_probes(project_root, work_dir, candidates, context)
    for row in rows:
        if row["path"] not in results:
            continue
        result = results[row["path"]]
        if "error" in result or result["inactive"] != (row["amd64_active"] is False):
            row["probe_review_reason"] = result.get("error") or "build activity changed; rerun preflight"
        else:
            row["kernel_kind"] = "hw-probe"
            row["non_amd64_go_impl"] = result["implementations"]


def run_cmd(argv: List[str], timeout: int = 10, env: Optional[Dict[str, str]] = None) -> Tuple[int, str]:
    """运行短命令并返回 (退出码, 合并输出)；命令缺失或超时不抛异常，返回 -1 与空串。"""
    try:
        proc = subprocess.run(
            argv,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=timeout,
            check=False,
            env=env,
        )
        return proc.returncode, (proc.stdout or "").strip()
    except (OSError, subprocess.SubprocessError):
        return -1, ""


def _file_size(path: Path) -> int:
    """返回文件字节数；文件在列目录与读取之间被删除等 OSError 场景按 0 计，不中断预检。"""
    try:
        return path.stat().st_size
    except OSError:
        return 0


def select_go_cpg(
    go_bins: List[Dict[str, str]],
    manifest_go_cpg: Optional[str] = None,
) -> Optional[Dict[str, str]]:
    """选出构建 plan9-cfg 用的 Go >= 1.23 工具链；登记表指定的实例命中时直接返回，否则取最高版本。"""
    manifest_real: Optional[str] = None
    if manifest_go_cpg:
        try:
            manifest_real = str(Path(manifest_go_cpg).resolve())
        except OSError:
            manifest_real = None

    eligible: List[Tuple[Tuple[int, int, int], int, Dict[str, str]]] = []
    for idx, gb_info in enumerate(go_bins):
        sv = parse_go_semver(str(gb_info.get("version") or ""))
        if not sv or sv < (1, 23, 0):
            continue
        if manifest_real and gb_info.get("path"):
            try:
                if str(Path(gb_info["path"]).resolve()) == manifest_real:
                    return gb_info
            except OSError:
                pass
        eligible.append((sv, -idx, gb_info))
    if not eligible:
        return None
    eligible.sort(reverse=True)
    return eligible[0][2]


def _project_cfg_go(tools: Dict[str, Any], go_version: str) -> Optional[str]:
    """仅按已探测到的版本选提取器。无匹配时保留宿主默认值，交由提取器处理未知实验标签。"""
    default = str(tools.get("go_cpg") or "") or None
    if not go_version:
        return default
    requested = go_version if go_version.startswith("go") else "go" + go_version
    short = re.fullmatch(r"go[0-9]+\.[0-9]+", requested)
    matching = []
    for info in tools.get("go_installations") or []:
        token = str(info.get("version") or "").removeprefix("go version ").split()
        if not token or not info.get("path"):
            continue
        if token[0] == requested or (short and token[0].startswith(requested + ".")):
            matching.append(info)
    selected = select_go_cpg(matching, default)
    return selected["path"] if selected else default


def _probe_cpu_and_sve() -> Tuple[List[str], str, Optional[int], Optional[int], str]:
    """读取 CPU 型号、特性与 SVE 向量长度；VL 探测复用 asm2arm_build 的 prctl/procfs 实现。"""
    features: List[str] = []
    cpu_model = ""
    cpuinfo = Path("/proc/cpuinfo")
    if cpuinfo.is_file():
        txt = cpuinfo.read_text(encoding="utf-8", errors="ignore")
        m_feat = re.search(r"(?m)^Features\s*:\s*(.+)$", txt)
        if m_feat:
            features = sorted(set(m_feat.group(1).split()))
        m_mod = re.search(r"(?m)^(?:Model name|Hardware)\s*:\s*(.+)$", txt)
        if m_mod:
            cpu_model = m_mod.group(1).strip()

    if not cpu_model:
        rc, out = run_cmd(["lscpu"])
        if rc == 0:
            m = re.search(r"(?m)^(?:BIOS )?Model name:\s*(.+)$", out)
            if m:
                cpu_model = m.group(1).strip()

    vl_info = _asm2arm_detect_vl()
    sve_vl_bytes: Optional[int] = vl_info.get("vl_bytes")
    sve_vl_bits: Optional[int] = vl_info.get("vl_bits")
    sve_vl_source: str = str(vl_info.get("vl_source") or "unknown")
    if vl_info.get("sve_supported") and "sve" not in features:
        features = sorted(set(features + ["sve"]))
    return features, cpu_model, sve_vl_bytes, sve_vl_bits, sve_vl_source


def _discover_go_installations(manifest: Dict[str, Any]) -> List[Dict[str, str]]:
    """汇集 PATH、登记表、常见安装目录与同级目录下的 Go 启动器，按 realpath 去重后逐一探测版本。"""
    go_bins: List[Dict[str, str]] = []
    seen_go: set = set()
    go_candidates = [shutil.which("go")]
    for k in ("go", "go_cpg"):
        entry = _go_entry(manifest.get(k))
        if entry:
            go_candidates.append(entry)
    registered = manifest.get("go_extra")
    for extra in (registered if isinstance(registered, list) else [registered]):
        entry = _go_entry(extra)
        if entry:
            go_candidates.append(entry)
    for pattern_root in (Path("/usr/local"), Path("/opt"), Path("/opt/kunpeng-migration")):
        if pattern_root.is_dir():
            for child in sorted(pattern_root.glob("go*")):
                gb = child / "bin" / "go"
                if gb.is_file():
                    go_candidates.append(str(gb))
    # 相对已找到的任意 Go 做同级工具链目录发现（如 /opt/go1.20 与 /opt/go1.21 并存）
    extra_siblings: List[str] = []
    for g in list(go_candidates):
        if not g or not os.access(g, os.X_OK):
            continue
        try:
            parent_tc = Path(g).resolve().parent.parent.parent
            if parent_tc.is_dir():
                for child in sorted(parent_tc.glob("go*/bin/go")):
                    if child.is_file():
                        extra_siblings.append(str(child))
        except (OSError, RuntimeError):
            continue
    go_candidates.extend(extra_siblings)

    for g in go_candidates:
        if not g or not os.access(g, os.X_OK):
            continue
        try:
            real = str(Path(g).resolve())
        except (OSError, RuntimeError):
            continue
        if real in seen_go:
            continue
        seen_go.add(real)
        version = probe_go_version(g, env=dict(isolated_go_environment(), GOTOOLCHAIN="local"))
        if version:
            go_bins.append({"path": g, "version": version})
    return go_bins


def _probe_aux_tools(manifest: Dict[str, Any], work_dir: Optional[Path], manifest_path: Path) -> Dict[str, Any]:
    """探测 Clang、objdump、AI Migration Tool 等辅助工具与目录写权限，返回 tools 子树里除 Go 外的字段。"""

    def find_tool(manifest_keys: List[str], candidates: List[str]) -> Optional[str]:
        """登记表键优先取可执行路径（支持 `~` 展开），否则按候选顺序在 PATH 或固定路径中查找。"""
        for k in manifest_keys:
            val = manifest.get(k)
            # 登记表值只接受纯可执行路径。
            if isinstance(val, str) and val:
                exe = os.path.expanduser(val)
                try:
                    if os.path.isfile(exe) and os.access(exe, os.X_OK):
                        return exe
                except OSError:
                    pass
        for cand in candidates:
            try:
                hit = pick_executable([cand], which=shutil.which, expanduser=True)
            except OSError:
                hit = None
            if hit:
                return hit
        return None

    clang_path = _discover_clang(manifest)
    clang_ver = ""
    if clang_path:
        rc, out = run_cmd([clang_path, "--version"])
        if rc == 0 and out:
            clang_ver = out.splitlines()[0]

    objdump_path = _discover_objdump(manifest)
    readelf_path = find_tool(["readelf"], ["readelf", "llvm-readelf"])
    ai_migration_path = _discover_ai_migration(manifest)
    benchstat_path = find_tool(
        ["benchstat"],
        [str(TOOLS_ROOT_DEFAULT / "benchstat" / "benchstat"), "/opt/kunpeng-migration/benchstat/benchstat", "benchstat"],
    )
    file_path = shutil.which("file")
    bazel_path = shutil.which("bazel")
    blade_path = shutil.which("blade")

    cpp_skill = Path(__file__).resolve().parent.parent.parent / "cpp-kunpeng-migration" / "SKILL.md"
    cpp_skill_path = str(cpp_skill) if cpp_skill.is_file() else None

    git_path = shutil.which("git")
    gcc_path = shutil.which("gcc")
    cxx_path = shutil.which("g++") or shutil.which("clang++")
    make_path = shutil.which("make")
    ninja_path = shutil.which("ninja")
    aarch64_gcc_path = shutil.which("aarch64-linux-gnu-gcc")

    reg_check_dir = manifest_path.parent
    while not reg_check_dir.exists() and reg_check_dir != reg_check_dir.parent:
        reg_check_dir = reg_check_dir.parent
    registry_writable = os.access(reg_check_dir, os.W_OK)

    tools_check_dir = TOOLS_ROOT_DEFAULT
    while not tools_check_dir.exists() and tools_check_dir != tools_check_dir.parent:
        tools_check_dir = tools_check_dir.parent
    tools_root_writable = os.access(tools_check_dir, os.W_OK)

    asm2arm_tc = _asm2arm_resolve_tc(work_dir=work_dir, manifest_path=manifest_path)
    return {
        "clang": {"path": clang_path, "version": clang_ver} if clang_path else None,
        "clang_ready": bool(clang_path),
        "custom_llvm_clang": asm2arm_tc.get("custom_clang") if asm2arm_tc.get("supports_go_frame") else None,
        "custom_clang_version": asm2arm_tc.get("custom_clang_version", ""),
        "supports_go_frame": bool(asm2arm_tc.get("supports_go_frame")),
        "asm2arm_tool": asm2arm_tc.get("asm2arm_tool"),
        "asm2arm_link_ld": asm2arm_tc.get("link_ld"),
        "asm2arm_ready": bool(asm2arm_tc.get("ready")),
        "asm2arm_missing": list(asm2arm_tc.get("missing") or []),
        "sonic_loader_dir": str(asm2arm_tc.get("sonic_loader_dir") or ""),
        "sonic_loader_ready": bool(asm2arm_tc.get("sonic_loader_ready")),
        "cmake": asm2arm_tc.get("cmake"),
        "git": git_path,
        "gcc": gcc_path,
        "cxx": cxx_path,
        "make": make_path,
        "ninja": ninja_path,
        "aarch64_gcc": aarch64_gcc_path,
        "file": file_path,
        "bazel": bazel_path,
        "blade": blade_path,
        "cpp_migration_skill": cpp_skill_path,
        "registry_writable": registry_writable,
        "tools_root_writable": tools_root_writable,
        "objdump": objdump_path,
        "readelf": readelf_path,
        "ai_migration": ai_migration_path,
        "benchstat": benchstat_path,
    }


def _dir_nonempty(path: Optional[Path]) -> bool:
    """判断目录是否存在且至少含一个条目；不可读或不存在按空处理。"""
    if path is None:
        return False
    try:
        return path.is_dir() and any(path.iterdir())
    except OSError:
        return False


def _resolve_probe_timeout(probe_timeout: Optional[float], config: Dict[str, Any]) -> float:
    """确定代理探针超时：命令行参数 > 环境变量 > tool-sources.json 配置。"""
    if probe_timeout is not None:
        return float(probe_timeout)
    env_value = os.environ.get("KUNPENG_GOPROXY_PROBE_TIMEOUT")
    if env_value:
        try:
            return float(env_value)
        except ValueError:
            pass
    try:
        return float(config.get("probe_timeout_sec") or 3)
    except (TypeError, ValueError):
        return 3.0


def _http_head_reachable(url: str, timeout: float) -> Tuple[bool, Optional[int], int]:
    """对候选代理 URL 发只读 HEAD 探针，返回 (是否可达, HTTP 状态码, 耗时毫秒)。

    仅 2xx/3xx 与 404/405 视为目标代理可达；网关/代理拦截的 400/401/403/407、5xx、连接错误与超时记为不可达。
    """
    start = time.monotonic()
    reachable = False
    status: Optional[int] = None
    if url:
        try:
            request = urllib.request.Request(url, method="HEAD")
            with urllib.request.urlopen(request, timeout=timeout) as response:
                raw_status = getattr(response, "status", None) or response.getcode()
                status = int(raw_status) if raw_status is not None else None
                reachable = status is not None and (200 <= status < 400 or status in (404, 405))
        except urllib.error.HTTPError as exc:
            status = int(exc.code) if exc.code is not None else None
            reachable = status is not None and (200 <= status < 400 or status in (404, 405))
        except (urllib.error.URLError, TimeoutError, socket.timeout, OSError, ValueError):
            reachable = False
    elapsed_ms = int((time.monotonic() - start) * 1000)
    return reachable, status, elapsed_ms


def _probe_go_module_env(
    go_bins: List[Dict[str, Any]],
    manifest: Dict[str, Any],
    work_dir: Optional[Path],
    *,
    no_network_probe: bool = False,
    probe_timeout: Optional[float] = None,
    manifest_path: Path = MANIFEST_DEFAULT,
) -> Dict[str, Any]:
    """采集 Go 模块代理原始值与本地缓存信号，按需执行只读 HEAD 探针并解析生效环境。"""
    config = load_go_module_env_config()
    keys = ("GOPROXY", "GOSUMDB", "GOMODCACHE", "GOPRIVATE", "GONOSUMDB", "GOTOOLCHAIN")
    raw_json: Dict[str, Any] = {}
    go_bin = next((str(entry.get("path")) for entry in go_bins if entry.get("path")), None)
    if go_bin:
        rc, out = run_cmd(
            [go_bin, "env", "-json", *keys],
            timeout=15,
            env=dict(os.environ, GOTOOLCHAIN="local"),
        )
        if rc == 0 and out:
            try:
                parsed = json.loads(out)
            except ValueError:
                parsed = {}
            if isinstance(parsed, dict):
                raw_json = parsed
    if raw_json:
        raw = {key.lower(): str(raw_json.get(key, "") or "") for key in keys}
        has_go = True
    else:
        raw = {key.lower(): str(os.environ.get(key, "") or "") for key in keys}
        has_go = False

    offline_root = (Path(work_dir) / "downloads" / "gomodcache") if work_dir is not None else None
    work_offline_nonempty = _dir_nonempty(offline_root)
    host_modcache = raw.get("gomodcache", "")
    host_gomodcache_nonempty = _dir_nonempty(Path(host_modcache)) if host_modcache else False
    registered = manifest.get("gomodcache")
    if isinstance(registered, str) and registered.strip():
        machine_dir = Path(registered)
    else:
        machine_dir = Path(str(config.get("cache_root_default") or ""))
    machine_shared_nonempty = _dir_nonempty(machine_dir)
    signals = {
        "work_dir_offline_nonempty": work_offline_nonempty,
        "machine_shared_nonempty": machine_shared_nonempty,
        "host_gomodcache_nonempty": host_gomodcache_nonempty,
    }

    skip_probe = bool(no_network_probe) or os.environ.get("KUNPENG_NO_NETWORK_PROBE") == "1"
    official = [str(v).strip() for v in (config.get("default_official_goproxies") or [])]
    candidates = [c for c in (config.get("probe_candidates") or []) if isinstance(c, dict)]
    first = candidates[0] if candidates else {}
    raw_goproxy = raw.get("goproxy", "").strip()
    effective: Dict[str, Any] = {}
    probes: List[Dict[str, Any]] = []
    probe_executed = False

    if raw_goproxy == "off":
        mode = "offline_explicit"
        effective["goproxy"] = "off"
        effective["gosumdb"] = "off"
    elif raw_goproxy and raw_goproxy not in official:
        mode = "custom"
        effective["goproxy"] = raw_goproxy
        effective["gosumdb"] = raw.get("gosumdb", "").strip()
    elif skip_probe or not has_go or work_offline_nonempty:
        if work_offline_nonempty:
            mode = "offline_cached"
            effective["goproxy"] = "off"
            effective["gosumdb"] = "off"
        else:
            mode = "probe_skipped"
            effective["goproxy"] = str(first.get("goproxy") or "")
            effective["gosumdb"] = str(first.get("gosumdb") or "")
    else:
        mode = "offline"
        timeout_sec = _resolve_probe_timeout(probe_timeout, config)
        probe_executed = True
        for candidate in candidates:
            url = str(candidate.get("probe_url") or "")
            reachable, status, elapsed_ms = _http_head_reachable(url, timeout_sec)
            probes.append({
                "id": str(candidate.get("id") or ""),
                "url": url,
                "reachable": reachable,
                "status": status,
                "elapsed_ms": elapsed_ms,
            })
            if reachable:
                mode = str(candidate.get("id") or "")
                effective["goproxy"] = str(candidate.get("goproxy") or "")
                effective["gosumdb"] = str(candidate.get("gosumdb") or "")
                break
        else:
            mode = "offline"
            effective["goproxy"] = "off"
            effective["gosumdb"] = "off"

    probe_work = Path(work_dir) if work_dir is not None else Path.cwd()
    modcache, cache_source = resolve_gomodcache(
        probe_work,
        preflight={"host": {"go_module_env": {"mode": mode, "effective": effective}}},
        manifest_path=manifest_path,
        base_env=os.environ,
        create=False,
    )
    effective["gomodcache"] = str(modcache)
    effective["cache_source"] = cache_source
    effective["gotoolchain"] = "local"
    return {
        "raw": raw,
        "local_cache_signals": signals,
        "mode": mode,
        "probe_executed": probe_executed,
        "probes": probes,
        "effective": effective,
    }


def probe_host(
    manifest_path: Path,
    work_dir: Optional[Path],
    *,
    no_network_probe: bool = False,
    probe_timeout: Optional[float] = None,
) -> Dict[str, Any]:
    """采集宿主机画像：CPU/SVE、Go 安装、辅助工具与磁盘；结果供阶段 1 报告与后续阶段复用。"""
    manifest = load_json_dict(manifest_path)
    arch = platform.machine()
    features, cpu_model, sve_vl_bytes, sve_vl_bits, sve_vl_source = _probe_cpu_and_sve()
    go_bins = _discover_go_installations(manifest)
    go_cpg_info = select_go_cpg(go_bins, _go_entry(manifest.get("go_cpg")))
    manifest_missing_keys = _check_manifest_missing_keys(manifest)
    aux = _probe_aux_tools(manifest, work_dir, manifest_path)
    go_module_env = _probe_go_module_env(
        go_bins, manifest, work_dir, no_network_probe=no_network_probe,
        probe_timeout=probe_timeout, manifest_path=manifest_path,
    )

    disk_target = work_dir if (work_dir and work_dir.exists()) else Path.cwd()
    st = shutil.disk_usage(disk_target)

    os_release = ""
    osr = Path("/etc/os-release")
    if osr.is_file():
        m = re.search(r'(?m)^PRETTY_NAME="?(.*?)"?$', osr.read_text(encoding="utf-8", errors="ignore"))
        if m:
            os_release = m.group(1)

    return {
        "arch": arch,
        "os": os_release or platform.platform(),
        "kernel": platform.release(),
        "cpu_model": cpu_model,
        "cpu_count": os.cpu_count() or 1,
        "features": features,
        "capabilities": {
            "asimd": "asimd" in features,
            "sve": "sve" in features,
            "sve2": "sve2" in features,
            "sve_vl_bytes": sve_vl_bytes,
            "sve_vl_bits": sve_vl_bits,
            "sve_vl_source": sve_vl_source,
            "crc32": "crc32" in features,
            "aes": "aes" in features,
            "pmull": "pmull" in features,
            "sha2": "sha2" in features,
            "sha3": "sha3" in features,
            "sha512": "sha512" in features,
            "atomics_lse": "atomics" in features,
            "asimddp": "asimddp" in features,
            "i8mm": "i8mm" in features,
            "bf16": "bf16" in features,
        },
        "manifest_loaded": bool(manifest),
        "manifest_missing_keys": manifest_missing_keys,
        "tools_root": str(TOOLS_ROOT_DEFAULT),
        "tools": {
            "go_installations": go_bins,
            "go_cpg": go_cpg_info["path"] if go_cpg_info else None,
            "go_cpg_version": go_cpg_info["version"] if go_cpg_info else "",
            "compat_go": None,  # scan_project 按 go.mod 要求重算后写回
            "clang": aux["clang"],
            "clang_ready": aux["clang_ready"],
            "custom_llvm_clang": aux["custom_llvm_clang"],
            "custom_clang_version": aux["custom_clang_version"],
            "supports_go_frame": aux["supports_go_frame"],
            "asm2arm_tool": aux["asm2arm_tool"],
            "asm2arm_link_ld": aux["asm2arm_link_ld"],
            "asm2arm_ready": aux["asm2arm_ready"],
            "asm2arm_missing": aux["asm2arm_missing"],
            "sonic_loader_dir": aux["sonic_loader_dir"],
            "sonic_loader_ready": aux["sonic_loader_ready"],
            "cmake": aux["cmake"],
            "git": aux["git"],
            "gcc": aux["gcc"],
            "cxx": aux["cxx"],
            "make": aux["make"],
            "ninja": aux["ninja"],
            "aarch64_gcc": aux["aarch64_gcc"],
            "file": aux["file"],
            "bazel": aux["bazel"],
            "blade": aux["blade"],
            "cpp_migration_skill": aux["cpp_migration_skill"],
            "registry_writable": aux["registry_writable"],
            "tools_root_writable": aux["tools_root_writable"],
            "objdump": aux["objdump"],
            "readelf": aux["readelf"],
            "ai_migration": aux["ai_migration"],
            "benchstat": aux["benchstat"],
            "python": platform.python_version(),
        },
        "disk_free_gb": round(st.free / (1024 ** 3), 2),
        "go_module_env": go_module_env,
    }


def walk_project_with_scope(project_root: Path) -> Tuple[List[Path], str]:
    """返回项目文件清单与扫描范围：Git 受控文件优先，非 Git 目录退回排除目录过滤的遍历。"""
    tracked = list_git_tracked_relpaths(project_root)
    if tracked is not None:
        return [project_root / rel for rel in tracked], "git-tracked"
    files: List[Path] = []
    for root, dirs, filenames in os.walk(project_root, followlinks=False):
        dirs[:] = sorted(d for d in dirs if d not in EXCLUDED_DIRS)
        root_path = Path(root)
        for fn in sorted(filenames):
            files.append(root_path / fn)
    return files, "directory-walk"


def _parse_gomod_text(txt: str) -> Dict[str, Any]:
    """解析 go.mod 文本：模块名、go/toolchain 指令、require 与 replace 声明（含块语法）。"""
    m_mod = re.search(r"(?m)^module\s+(\S+)", txt)
    m_go = re.search(r"(?m)^go\s+(\S+)", txt)
    m_tc = re.search(r"(?m)^toolchain\s+(\S+)", txt)
    replaces: List[str] = []
    requires: List[List[str]] = []
    block: Optional[str] = None
    for raw_line in txt.splitlines():
        line = raw_line.split("//", 1)[0].strip()
        if not line:
            continue
        if block is not None:
            if line == ")":
                block = None
                continue
            if block == "require":
                m_req = re.match(r"^([a-zA-Z0-9._\-/]+\.[a-zA-Z0-9._\-/]+)\s+(v\S+)", line)
                if m_req:
                    requires.append([m_req.group(1), m_req.group(2)])
            elif block == "replace" and "=>" in line:
                replaces.append(line)
            continue
        if re.match(r"^require\s*\($", line):
            block = "require"
            continue
        if re.match(r"^replace\s*\($", line):
            block = "replace"
            continue
        m_sreq = re.match(r"^require\s+([a-zA-Z0-9._\-/]+\.[a-zA-Z0-9._\-/]+)\s+(v\S+)$", line)
        if m_sreq:
            requires.append([m_sreq.group(1), m_sreq.group(2)])
            continue
        if line.startswith("replace "):
            rhs_part = line[len("replace "):].strip()
            if "=>" in rhs_part:
                replaces.append(rhs_part)
    return {
        "module": m_mod.group(1) if m_mod else "",
        "go_version": m_go.group(1) if m_go else "",
        "toolchain": m_tc.group(1) if m_tc else "",
        "require_count": len(requires),
        "replaces": replaces[:20],
        "requires": requires,
    }


def _scan_gomod(
    p: Path,
    rel: str,
    rel_dir: str,
    all_gomods: List[str],
    all_gomod_details: List[Dict[str, Any]],
    avo_mod_info_by_dir: Dict[str, Dict[str, Any]],
) -> None:
    """登记并解析一个 go.mod：路径入清单、声明入明细，并记录 avo 模块替换证据。"""
    try:
        mod_txt = p.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return
    all_gomods.append(rel)
    parsed_mod = _parse_gomod_text(mod_txt)
    all_gomod_details.append({"path": rel, **parsed_mod})
    avo_mods = sorted(set(re.findall(r"([A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*/avo)\b", mod_txt)))
    has_replace = bool(re.search(r"(?m)(?:^replace\s+|^\s+)[^\n]*/avo\b[^\n]*=>", mod_txt))
    if avo_mods or has_replace:
        avo_mod_info_by_dir[rel_dir] = {"has_avo_replace": has_replace, "avo_modules": avo_mods}


def _lookup_avo_mod(avo_mod_info_by_dir: Dict[str, Dict[str, Any]], file_rel_dir: str) -> Dict[str, Any]:
    """沿父目录向上查最近的 avo 模块替换信息；查不到时返回空证据。"""
    cur = Path(file_rel_dir)
    while True:
        key = cur.as_posix()
        if key in avo_mod_info_by_dir:
            return avo_mod_info_by_dir[key]
        if key in (".", ""):
            break
        cur = cur.parent
    return {"has_avo_replace": False, "avo_modules": []}


def _read_head_bytes(path: Path, limit: int) -> str:
    """只读文件前 limit 字节（不读全文）；读不到时返回空串。"""
    try:
        with path.open("r", encoding="utf-8", errors="ignore") as handle:
            return handle.read(limit)
    except OSError:
        return ""


def _detect_sonic_native_config(p: Path, rel: str, suf: str) -> bool:
    """按路径与内容特征判定是否属于 Sonic Native 生成链；只认元数据与绑定 API，不读生成逻辑。

    构建脚本（Makefile/makefile/.mk/.sh）不再受 Sonic Native 路径作用域限制：根目录
    Makefile 才是生成链的真实入口。Go 非测试文件保留路径门控，避免误判普通 loader 包。
    """
    if p.name in ("Makefile", "makefile") or suf in (".mk", ".sh"):
        cfg_txt = _read_head_bytes(p, 16384)
        # 纯注释行里的工具名只是文档说明，不构成配置证据。
        body = "\n".join(line for line in cfg_txt.splitlines() if not line.lstrip().startswith("#"))
        return bool(re.search(r"\b(?:asm2arm_tool|asm2arm|asm2asm)\b|--goproto", body))
    if suf == ".go" and not p.name.endswith("_test.go"):
        if not in_sonic_native_scope(rel):
            return False
        head_txt = _read_head_bytes(p, 16384)
        # ponytail: 内容门只认 3 个 loader API 名与前 16 KB，上游改名或调用点后移会静默掉路线；
        # 升级路径：改这一行正则或按整文件扫描（放宽到纯路径会误判普通 /loader/ 目录）。
        return bool(re.search(r"\b(?:WrapGoC|loader\.Load|loader\.CFunc)\b|asm2arm|asm2asm", head_txt))
    return False


# Sonic Native 入口在源架构上的两种形态。JIT：机器码文本由 loader 在运行时装载，证据是
# WrapGoC 调用或 loader.CFunc 元数据；这里的 JIT 不是类型 JIT 编译器，loader.Load 不算证据。
# SL：生成的 Plan 9 汇编静态链接，证据是带生成标记且定义了入口符号的 .s，或「入口地址加偏移」的子例程表。
_SONIC_WRAPGOC_RE = re.compile(r"\b(?:loader\.)?WrapGoC\s*\(")
_SONIC_CFUNC_RE = re.compile(r"\bloader\.CFunc\b")
_GO_FUNC_DECL_PREFIX_RE = re.compile(r"\bfunc\s*(?:\([^)]*\)\s*)?$")
_SONIC_SL_FORM_RE = re.compile(r"\b__\w*entry__\(\)\s*\+")
_SONIC_SL_ENTRY_TEXT_RE = re.compile(r"^TEXT\s+·__\w*entry__\(SB\)", re.MULTILINE)
_NON_SOURCE_ARCHES = frozenset({
    "arm64", "arm", "386", "ppc64", "ppc64le", "riscv64", "s390x", "loong64",
    "mips", "mipsle", "mips64", "mips64le", "wasm",
})
# 按指令集档位命名的目录：文件名与构建标签都不限架构时，用所在目录判断归属。
_SOURCE_ISA_DIRS = frozenset({"amd64", "x86", "x86_64", "sse", "sse2", "sse4", "sse42", "avx", "avx2", "avx512"})
_TARGET_ISA_DIRS = frozenset({"arm64", "aarch64", "neon", "asimd", "sve", "sve2"})
SONIC_MODE_EVIDENCE_LIMIT = 20


def _source_arch_scope(rel: str, tags: List[str]) -> str:
    """文件相对源架构 amd64 的归属：`amd64`（限定源架构）、`neutral`（不限架构）或空串（其他架构）。

    依次看文件名后缀、构建标签、所在目录的指令集档位名；前一项给出结论就不再看后一项。
    """
    *dirs, name = rel.split("/")
    parts = set(name.rsplit(".", 1)[0].split("_"))
    if "amd64" in parts:
        return "amd64"
    if parts & _NON_SOURCE_ARCHES:
        return ""
    tag_str = " ".join(tags)
    if re.search(r"(?<![!\w])amd64\b", tag_str):
        return "amd64"
    if re.search(r"(?<![!\w])(?:%s)\b" % "|".join(sorted(_NON_SOURCE_ARCHES)), tag_str):
        return ""
    if _SOURCE_ISA_DIRS.intersection(dirs):
        return "amd64"
    if _TARGET_ISA_DIRS.intersection(dirs):
        return ""
    return "neutral"


def _has_sonic_jit_form(code_only: str) -> bool:
    """去注释后的 Go 源码里有 loader.CFunc 元数据或 WrapGoC 调用；WrapGoC 的函数声明本身不算。"""
    if _SONIC_CFUNC_RE.search(code_only):
        return True
    for match in _SONIC_WRAPGOC_RE.finditer(code_only):
        line_start = code_only.rfind("\n", 0, match.start()) + 1
        if not _GO_FUNC_DECL_PREFIX_RE.search(code_only[line_start:match.start()]):
            return True
    return False


def _sonic_go_mode_evidence(rel: str, tags: List[str], code_only: str) -> Optional[Tuple[str, str]]:
    """Sonic Native 作用域内的非测试 Go 文件给出的入口形态证据，返回 (模式, 架构归属)；没有证据返回 None。"""
    scope = _source_arch_scope(rel, tags)
    if not scope:
        return None
    if _has_sonic_jit_form(code_only):
        return "JIT", scope
    if _SONIC_SL_FORM_RE.search(code_only):
        return "SL", scope
    return None


def _sonic_asm_mode_evidence(pending_asms: List[Tuple[Path, str, str]]) -> List[Tuple[str, str, str]]:
    """带生成标记且头部定义了入口符号的源架构 `.s` 是 SL 形态证据，返回 (模式, 架构归属, 路径) 列表。

    只带生成标记、没有入口符号的 `.s`（例如运行时辅助桩）不算证据。
    """
    found: List[Tuple[str, str, str]] = []
    for p, rel, _rel_dir in pending_asms:
        head = _read_asm_head_lines(p)
        if not _is_sonic_native_generated_head(head) or not _SONIC_SL_ENTRY_TEXT_RE.search("\n".join(head)):
            continue
        scope = _source_arch_scope(rel, extract_build_tags("\n".join(head)))
        if scope:
            found.append(("SL", scope, rel))
    return found


def _sonic_native_mode_info(evidence: List[Tuple[str, str, str]]) -> Dict[str, Any]:
    """按源架构证据判定 Sonic Native 入口的原模式；限定 amd64 的证据优先于不限架构的文件。

    `original_mode` 取 `JIT`、`SL`、`mixed`（两种形态并存）或 `unknown`（没有证据）。
    """
    for scope in ("amd64", "neutral"):
        jit = sorted(rel for mode, sc, rel in evidence if sc == scope and mode == "JIT")
        sl = sorted(rel for mode, sc, rel in evidence if sc == scope and mode == "SL")
        if jit or sl:
            return {
                "original_mode": "mixed" if jit and sl else ("JIT" if jit else "SL"),
                "evidence_scope": scope,
                "jit_evidence": jit[:SONIC_MODE_EVIDENCE_LIMIT],
                "sl_evidence": sl[:SONIC_MODE_EVIDENCE_LIMIT],
            }
    return {"original_mode": "unknown", "evidence_scope": "", "jit_evidence": [], "sl_evidence": []}


def _is_non_prod(rel_path: str) -> bool:
    """vendor 与 testdata 下的文件不参与生产代码信号扫描。"""
    parts = Path(rel_path).parts
    return any(pt in ("vendor", "testdata") for pt in parts)


def _has_ignore_tag_file(path: Path) -> bool:
    """文件头部构建标签含 ignore 时返回 True（上游用 `go:build ignore` 保护的生成源）。"""
    try:
        txt = path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return False
    return any("ignore" in tag for tag in extract_build_tags(txt))


def detect_build_system(
    project_root: Path,
    all_files: List[Path],
    file_scope: str = "directory-walk",
) -> Dict[str, Any]:
    """判定主构建系统与封装层，并解析根 go.mod 摘要；git-tracked 范围按相对路径集合判断。"""
    if file_scope == "git-tracked":
        rel_set = {p.relative_to(project_root).as_posix() for p in all_files}

        def has_file(name: str) -> bool:
            """git-tracked 范围：相对路径命中且磁盘上确为文件。"""
            return name in rel_set and (project_root / name).is_file()

        has_vendor = any(rel == "vendor" or rel.startswith("vendor/") for rel in rel_set)
    else:
        top_names = {p.name for p in project_root.iterdir() if p.name not in EXCLUDED_DIRS}

        def has_file(name: str) -> bool:
            """目录遍历范围：只看项目根顶层文件名。"""
            return name in top_names and (project_root / name).is_file()

        has_vendor = (project_root / "vendor").is_dir()

    has_gomod = has_file("go.mod")
    has_bazel = (
        has_file(".bazelversion")
        or has_file("WORKSPACE")
        or has_file("MODULE.bazel")
    )
    has_make = any(has_file(n) for n in ("Makefile", "makefile", "GNUmakefile"))
    has_blade = has_file("BLADE_ROOT")

    primary = "go_mod"
    if has_bazel:
        primary = "bazel"
    elif has_gomod:
        primary = "go_mod"
    elif has_make:
        primary = "make"
    elif has_blade:
        primary = "blade"

    wrappers = []
    if has_make and primary != "make":
        wrappers.append("make")

    go_mod_info: Dict[str, Any] = {}
    if has_gomod:
        try:
            txt = (project_root / "go.mod").read_text(encoding="utf-8", errors="ignore")
        except OSError:
            txt = ""
        parsed_root = _parse_gomod_text(txt)
        go_mod_info = {
            "module": parsed_root["module"],
            "go_version": parsed_root["go_version"],
            "toolchain": parsed_root["toolchain"],
            "require_count": parsed_root["require_count"],
            "replaces": parsed_root["replaces"],
        }

    return {
        "primary": primary,
        "wrappers": wrappers,
        "go_mod": go_mod_info,
        "has_vendor": has_vendor,
    }


def extract_build_tags(text: str) -> List[str]:
    """`//go:build` / `// +build` 约束行；Go 要求它们出现在 package 子句与任何非注释非空行之前。"""
    tags: List[str] = []
    in_block = False
    for raw in text.splitlines():
        s = raw.strip()
        if in_block:
            in_block = "*/" not in s
            continue
        if s.startswith("/*"):
            in_block = "*/" not in s
            continue
        if s.startswith("//go:build ") or s.startswith("// +build "):
            tags.append(s)
        elif s and not s.startswith("//"):
            break
    # ponytail: 只按行识别块注释起止，约束与 `/*` 或 `*/` 同行时不收集（升级：按 token 解析注释）。
    return tags


def _asm_arch_hint(name: str, constraint_verdict: Optional[str]) -> str:
    """汇编目标架构提示：文件名架构分量优先；无分量时采用共享 go/build 约束判定；否则 unknown。

    文件名只认下划线分隔的完整 `amd64`/`arm64` 分量（`arch_filename_component` 单一规则），
    `amd64foo` 等子串不再当作架构（这类名字按 go/build 规则不构成后缀，归入约束判定）。
    判定值 None（缺 Go、判定失败）与 "unknown"（判定运行但约束缺损等）同样视为未能判定。
    """
    if arch_filename_component(name, "amd64"):
        return "amd64"
    if arch_filename_component(name, "arm64"):
        return "arm64"
    if constraint_verdict in ("amd64", "arm64"):
        return constraint_verdict
    return "unknown"


_SONIC_NATIVE_GEN_MARKERS = (
    "code generated by asm2asm", "code generated by asm2arm", "asm2arm_tool",
)


def _is_sonic_native_generated_head(head_lines: List[str]) -> bool:
    """汇编头部是否带 Sonic Native 生成标记（asm2asm/asm2arm/asm2arm_tool，忽略大小写）。"""
    blob = "\n".join(head_lines).lower()
    return any(marker in blob for marker in _SONIC_NATIVE_GEN_MARKERS)


def _read_asm_head_lines(path: Path, limit: int = 16) -> List[str]:
    """只读汇编文件头部 limit 行（单行截断 8 KB），用于生成器标记识别，不读全文。"""
    head: List[str] = []
    try:
        with path.open("r", encoding="utf-8", errors="ignore") as handle:
            for _ in range(limit):
                line = handle.readline(8192)
                if not line:
                    break
                head.append(line.rstrip("\n"))
    except OSError:
        return []
    return head


def _asm_generated_by(lines: List[str], pkg_has_avo: bool) -> Tuple[str, bool]:
    """识别汇编文件的生成器来源；返回 (来源, 是否生成产物)，头部生成标记与包内 avo 证据共同判定。"""
    if _is_sonic_native_generated_head(lines[:16]):
        return "sonic-native", True
    head_lower = "\n".join(lines[:10]).lower()
    is_generated = any(
        "code generated" in line.lower() or "do not edit" in line.lower()
        for line in lines[:10]
    )
    if "code generated by command: go run" in head_lower or "generated by avo" in head_lower or (is_generated and pkg_has_avo):
        return "avo", is_generated
    if is_generated:
        return "unknown", is_generated
    return "", is_generated


def _asm_go_fallbacks(
    pkg_files: List[str],
    pkg_go_info: Optional[List[Tuple[str, List[str]]]],
) -> Tuple[List[str], List[str]]:
    """收集包内纯 Go 回退文件（命名约定、!amd64/负向标签文件）与包级负向标签。"""
    go_fallback_files: List[str] = []
    seen_fb = set()
    for fn in pkg_files:
        if fn.endswith(FALLBACK_SUFFIXES) and fn not in seen_fb:
            seen_fb.add(fn)
            go_fallback_files.append(fn)
    neg_tags_pkg: List[str] = []
    seen_neg = set()
    for go_name, go_tags in pkg_go_info or []:
        if go_name.endswith("_test.go"):
            continue
        tblob = " ".join(go_tags)
        if "!amd64" in tblob or any(nt in tblob for nt in ("noasm", "noasmtest", "purego")):
            if go_name not in seen_fb:
                seen_fb.add(go_name)
                go_fallback_files.append(go_name)
        for nt in NEGATIVE_TAGS:
            if nt not in seen_neg and re.search(rf"\b{nt}\b", tblob):
                seen_neg.add(nt)
                neg_tags_pkg.append(nt)
    return go_fallback_files, neg_tags_pkg


def _asm_upstream_c(
    sources: UpstreamScan,
    rel: str,
    text_syms: List[str],
    generated_by: str,
    is_generated: bool,
) -> Tuple[Optional[Dict[str, Any]], str, bool]:
    """嗅探 amd64 汇编的上游 C 生成源；返回 (线索字典, 可能修正的生成来源, 是否生成产物)。"""
    upstream_c: Optional[Dict[str, Any]] = None
    try:
        sniff_res = sources.sniff(rel, text_syms)
        if sniff_res.get("found") or sniff_res.get("generator_tool"):
            upstream_c = {
                "found": bool(sniff_res.get("found")),
                "generator_tool": sniff_res.get("generator_tool", ""),
                "candidates": [
                    {
                        "file": c.get("file"),
                        "kind": c.get("kind"),
                        "explicit_ref": c.get("explicit_ref"),
                        "has_ignore_tag": c.get("has_ignore_tag"),
                    }
                    for c in (sniff_res.get("candidates") or [])
                ],
                "symbol_matches": sniff_res.get("symbol_matches") or {},
            }
            if generated_by in ("", "unknown") and sniff_res.get("generator_tool") in ("c2goasm", "asm2plan9s"):
                generated_by = sniff_res["generator_tool"]
                is_generated = True
    except (OSError, ValueError):
        upstream_c = None
    return upstream_c, generated_by, is_generated


def scan_asm_file(
    path: Path,
    rel: str,
    pkg_files: List[str],
    pkg_go_info: Optional[List[Tuple[str, List[str]]]] = None,
    pkg_benchmarks: Optional[List[str]] = None,
    pkg_has_avo: bool = False,
    project_root: Optional[Path] = None,
    constraint_verdict: Optional[str] = None,
    judged: bool = True,
    sources: Optional[UpstreamScan] = None,
) -> Dict[str, Any]:
    """扫描单个 Plan 9 汇编文件，产出符号、ISA、回退与上游 C 线索等元数据。

    文件在列目录与读取之间被删除时按空内容降级、大小记 0，不中断整个预检（TOCTOU）。
    `constraint_verdict` 是共享 go/build 批量判定给出的架构归属（amd64/arm64/shared/
    inactive/unknown）；`judged` 为 False 表示本轮判定进程未运行（缺工具、工作目录不可用
    或判定失败），此时文件名候选同样进入待确认，不得只凭文件名放行。
    """
    try:
        txt = path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        txt = ""
    lines = txt.splitlines()
    text_syms = extract_text_symbols(txt)
    tags = extract_build_tags(txt)
    isa_tags = [name for name, pat in ISA_PATTERNS.items() if pat.search(txt)]
    if not isa_tags:
        isa_tags = ["SCALAR"]

    name = path.name
    filename_arch = arch_filename_component(name, "amd64") or arch_filename_component(name, "arm64")
    arch_hint = _asm_arch_hint(name, constraint_verdict)
    # 判定进程未运行或缺工具：所有 .s 候选（含文件名分量候选）都进待确认，保守不放行，
    # 成功重扫后恢复；判定已运行时只有 unknown（含漏行、缺损）待确认。
    arch_pending = not judged or constraint_verdict in (None, "unknown")

    generated_by, is_generated = _asm_generated_by(lines, pkg_has_avo)

    go_fallback_files, neg_tags_pkg = _asm_go_fallbacks(pkg_files, pkg_go_info)
    has_go_fallback = bool(go_fallback_files)
    # 名义 amd64 与两端准入为 amd64 的文件（约束归属 amd64/shared）都计算内核类型，
    # 供 hw-probe 豁免与路线依据使用；纯 arm64/不生效文件维持 other。
    if arch_hint == "amd64" or constraint_verdict in ("amd64", "shared"):
        kernel_kind = classify_asm_kernel(txt, len(lines), isa_tags)
    else:
        kernel_kind = "other"
    upstream_c: Optional[Dict[str, Any]] = None
    if (arch_hint == "amd64" or constraint_verdict in ("amd64", "shared")) \
            and project_root is not None:
        upstream_c, generated_by, is_generated = _asm_upstream_c(
            sources or UpstreamScan(project_root), rel, text_syms, generated_by, is_generated
        )

    return {
        "path": rel,
        "arch": arch_hint,
        "constraint_verdict": constraint_verdict,
        "arch_pending": arch_pending,
        "amd64_active": None,
        "arm64_active": None,
        "has_sibling_arm64": False,
        "sibling_arm64_file": "",
        "sibling_unverified_reason": "",
        "bytes": _file_size(path),
        "lines": len(lines),
        "text_symbols": text_syms,
        "text_count": len(text_syms),
        "isa_tags": isa_tags,
        "build_tags": tags,
        "has_go_fallback": has_go_fallback,
        "go_fallback_files": sorted(go_fallback_files),
        "pkg_benchmarks": sorted(set(pkg_benchmarks or [])),
        "kernel_kind": kernel_kind,
        "non_amd64_go_impl": [],
        "_query_hint": kernel_kind != "other" and bool(_query_hint().search(txt)),
        "negative_tags_in_pkg": neg_tags_pkg,
        "is_generated": is_generated,
        "generated_by": generated_by,
        "upstream_c_sources": upstream_c,
    }


def strip_go_comments(txt: str) -> str:
    """去掉 Go 行注释与块注释（保留字符串字面量），用于准确识别 import 等信号。"""
    return _GO_COMMENT_OR_STR_RE.sub(
        lambda m: "" if m.group(0).startswith(("//", "/*")) else m.group(0),
        txt,
    )


def is_missing_arm64_accel_file(rel: str, tags: List[str]) -> bool:
    """只选待判定的 Go 构建约束。出现 arm64 字样不能证明目标端选入该文件。"""
    if Path(rel).name.endswith(("_amd64.go", "_asm.go", "_test.go")) or not tags:
        return False
    expr = " ".join(tags)
    if not re.search(r"(?<![!])\bamd64\b", expr):
        return False
    return any(arch in expr for arch in ("ppc64le", "riscv64", "s390x", "386", "wasm")) or (
        "nounsafe" in expr or "!purego" in expr
    )


def in_sonic_native_scope(rel: str) -> bool:
    """路径或文件名表明属于 Sonic Native JIT/SL 生成链，仅凭路径判定，不读内容。"""
    return "native_amd64" in rel or "/native/" in f"/{rel}" or "/loader/" in f"/{rel}"


def _scan_go_file(
    p: Path,
    rel: str,
    rel_dir: str,
    avo_mod_info_by_dir: Dict[str, Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    """扫描单个 .go 文件，返回基准、负向标签、avo、CGO 与构建标签审计信号；文件消失时返回 None。"""
    try:
        txt = p.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return None
    tags = extract_build_tags(txt)
    tag_str = " ".join(tags)
    is_test = p.name.endswith("_test.go")
    signals: Dict[str, Any] = {
        "tags": tags, "benchmarks": [], "negative_tags": [],
        "avo": None, "avo_dirs": [], "cgo": None, "audit_records": [], "sonic_mode": None,
    }
    if is_test:
        signals["benchmarks"] = re.findall(r"(?m)^func\s+(Benchmark\w+)\s*\(", txt)
    elif tags:
        signals["negative_tags"] = [nt for nt in NEGATIVE_TAGS if re.search(rf"\b{nt}\b", tag_str)]

    # 通过 Go import 识别 avo 生成器（不限于 _generate/ 目录）
    code_only = strip_go_comments(txt)
    if not is_test and in_sonic_native_scope(rel):
        signals["sonic_mode"] = _sonic_go_mode_evidence(rel, tags, code_only)
    m_avo = re.search(r'"([^"\s]+/avo)(?:/(?:build|gotypes|operand|reg|attr|ir|x86|arm64))?"', code_only)
    if not is_test and m_avo:
        avo_module = m_avo.group(1)
        mod_meta = _lookup_avo_mod(avo_mod_info_by_dir, rel_dir)
        is_custom_avo_fork = bool(
            (avo_module and avo_module != "github.com/mmcloughlin/avo")
            or mod_meta.get("has_avo_replace")
        )
        mentions_arm64 = bool(re.search(r"\barm64\b", txt, re.I))
        go_generate_mentions_arm64 = bool(re.search(r"(?m)^//go:generate\b[^\n]*\barm64\b", txt))
        has_real_arm64_codegen = bool(
            re.search(r'"[^"]*\barm64\b[^"]*"|\barm64\b', code_only)
            and not re.search(r'\bConstraintExpr\("!arm64"\)', code_only)
        )
        # 自定义 avo fork 本身不证明具备 ARM64 代码生成能力：只认真实证据。
        has_arm64_capability = bool(has_real_arm64_codegen or go_generate_mentions_arm64)
        signals["avo"] = {
            "path": rel, "avo_module": avo_module, "is_custom_avo_fork": is_custom_avo_fork,
            "mentions_arm64": mentions_arm64, "go_generate_mentions_arm64": go_generate_mentions_arm64,
            "has_real_arm64_codegen": has_real_arm64_codegen, "has_arm64_capability": has_arm64_capability,
            "fork_arm64_unverified": bool(is_custom_avo_fork and not has_arm64_capability),
        }
        signals["avo_dirs"] = [rel_dir]
        if Path(rel_dir).name.lstrip("_.") in ("generate", "gen"):
            signals["avo_dirs"].append(Path(rel_dir).parent.as_posix())

    # CGO 识别
    if 'import "C"' in txt or "#cgo " in txt:
        signals["cgo"] = {
            "path": rel,
            "has_x86_intrinsics": bool(re.search(r"\b(?:_mm|_mm256|_mm512|__m128|__m256|__m512)\w*", txt)),
            "has_inline_asm": bool(re.search(r"\b(?:__asm__|asm\s+volatile)\b", txt)),
        }

    # 构建标签审计
    record = {"path": rel, "tags": tags}
    if any(nt in tag_str for nt in NEGATIVE_TAGS):
        signals["audit_records"].append(("negative_fallback", record))
    if "!arm64" in tag_str:
        signals["audit_records"].append(("not_arm64", record))
    if "!amd64" in tag_str and "!arm64" not in tag_str:
        signals["audit_records"].append(("bare_not_amd64", record))
    if is_missing_arm64_accel_file(rel, tags):
        signals["audit_records"].append(("missing_accel", record))
    return signals


def _scan_project_files(project_root: Path, all_files: List[Path]) -> Dict[str, Any]:
    """单遍遍历项目文件，产出构建系统输入、汇编目标、Go 信号与 Sonic Native 证据的中间态。"""
    by_dir: Dict[str, List[str]] = {}
    for p in all_files:
        by_dir.setdefault(p.parent.relative_to(project_root).as_posix(), []).append(p.name)

    go_info_by_dir: Dict[str, List[Tuple[str, List[str]]]] = {}
    benchmarks_by_dir: Dict[str, List[str]] = {}
    avo_mod_info_by_dir: Dict[str, Dict[str, Any]] = {}
    detected_neg_tags: set = set()
    avo_gen_dirs: set = set()
    avo_pkg_dirs: set = set()
    pending_asms, raw_c_cpp_files, gnu_asm_files, all_gomods, all_gomod_details = [], [], [], [], []
    cgo_files, vendor_bins = [], []
    negative_tag_files, not_arm64_files, not_amd64_fallback_files, missing_arm64_accel_files = [], [], [], []
    avo_generators: List[Dict[str, Any]] = []
    sonic_native = False
    sonic_mode_evidence: List[Tuple[str, str, str]] = []
    go_file_count = 0
    audit_sinks = {
        "negative_fallback": negative_tag_files, "not_arm64": not_arm64_files,
        "bare_not_amd64": not_amd64_fallback_files, "missing_accel": missing_arm64_accel_files,
    }

    for p in all_files:
        if p.is_symlink() or not p.is_file():
            continue
        rel = p.relative_to(project_root).as_posix()
        rel_dir = p.parent.relative_to(project_root).as_posix()
        suf = p.suffix

        # vendor 预编译产物：file 识别后仅登记路径与识别结果
        if rel.startswith("vendor/") and suf in (".so", ".a", ".dylib", ".dll"):
            rc, out = run_cmd(["file", str(p)])
            vendor_bins.append({"path": rel, "file_info": out if rc == 0 else "unknown"})
            continue

        if _is_non_prod(rel):
            continue

        if p.name == "go.mod":
            _scan_gomod(p, rel, rel_dir, all_gomods, all_gomod_details, avo_mod_info_by_dir)
            continue

        # Native loader 识别（仅元数据/路径/绑定 API，不读生成逻辑）
        if not sonic_native and (suf in (".go", ".c", ".mk", ".sh") or p.name in ("Makefile", "makefile")) \
                and _detect_sonic_native_config(p, rel, suf):
            sonic_native = True

        if suf == ".S":
            gnu_asm_files.append(rel)
            continue

        if suf in (".c", ".cc", ".cpp", ".cxx"):
            raw_c_cpp_files.append((rel, rel_dir))
            continue

        if suf == ".s":
            pending_asms.append((p, rel, rel_dir))
            continue

        if suf != ".go":
            continue
        go_file_count += 1
        signals = _scan_go_file(p, rel, rel_dir, avo_mod_info_by_dir)
        if signals is None:
            continue
        go_info_by_dir.setdefault(rel_dir, []).append((p.name, signals["tags"]))
        if signals["benchmarks"]:
            benchmarks_by_dir.setdefault(rel_dir, []).extend(signals["benchmarks"])
        detected_neg_tags.update(signals["negative_tags"])
        if signals["avo"]:
            avo_generators.append(signals["avo"])
            avo_gen_dirs.add(rel_dir)
            avo_pkg_dirs.update(signals["avo_dirs"])
        if signals["cgo"]:
            cgo_files.append(signals["cgo"])
        if signals["sonic_mode"]:
            sonic_mode_evidence.append((*signals["sonic_mode"], rel))
        for sink_key, audit_record in signals["audit_records"]:
            audit_sinks[sink_key].append(audit_record)

    return {
        "by_dir": by_dir, "go_info_by_dir": go_info_by_dir, "benchmarks_by_dir": benchmarks_by_dir,
        "detected_neg_tags": detected_neg_tags, "pending_asms": pending_asms,
        "cgo_files": cgo_files, "raw_c_cpp_files": raw_c_cpp_files, "gnu_asm_files": gnu_asm_files,
        "avo_generators": avo_generators, "avo_gen_dirs": avo_gen_dirs, "avo_pkg_dirs": avo_pkg_dirs,
        "all_gomods": all_gomods, "all_gomod_details": all_gomod_details,
        "sonic_native": sonic_native, "sonic_mode_evidence": sonic_mode_evidence,
        "vendor_bins": vendor_bins, "go_file_count": go_file_count,
        "negative_tag_files": negative_tag_files, "not_arm64_files": not_arm64_files,
        "not_amd64_fallback_files": not_amd64_fallback_files,
        "missing_arm64_accel_files": missing_arm64_accel_files,
    }


def _recompute_compat_go(host: Optional[Dict[str, Any]], build_sys: Dict[str, Any]) -> None:
    """按 go.mod 版本要求从已装 Go 中选最旧的兼容版本，写回 host["tools"]["compat_go"]。"""
    if host is None:
        return
    tools_ref = host.get("tools") or {}
    go_mod_ver_req = str((build_sys.get("go_mod") or {}).get("go_version") or "")
    if not go_mod_ver_req and build_sys.get("go_mods"):
        best_pair: Optional[Tuple[int, int]] = None
        for md in build_sys["go_mods"]:
            gv = str(md.get("go_version") or "")
            vp = parse_go_ver_pair(gv)
            if vp and (best_pair is None or vp > best_pair):
                best_pair = vp
                go_mod_ver_req = gv
    tools_ref["compat_go"] = select_compat_go(tools_ref.get("go_installations") or [], go_mod_ver_req)

def _record_arm64_candidates(asm_files: List[Dict[str, Any]]) -> None:
    """按目录和普通包内 TEXT 查重。异名和拆分实现只供复核，不据此缩小迁移范围。"""
    targets = [a for a in asm_files if amd64_target_state(a) == "target"]
    if not targets:
        return
    sources, peers = {}, {}
    for entry in asm_files:
        if amd64_target_state(entry) == "unverified":
            continue
        path = entry["path"]
        parent = Path(path).parent
        for symbol in entry.get("text_symbols") or ():
            # 索引只接受 ·Name，排除本地静态名、包限定、偏移和 ABI 修饰。
            if symbol == "·_" or not re.fullmatch(r"·[^\W\d]\w*", symbol):
                continue
            key = parent, symbol
            if entry["amd64_active"]:
                sources[key] = sources.get(key, 0) + 1
            if entry["arm64_active"]:
                counts = peers.setdefault(key, {})
                counts[path] = counts.get(path, 0) + 1

    for entry in targets:
        parent = Path(entry["path"]).parent
        matches, duplicates = [], []
        for name in sorted(set(entry.get("text_symbols") or ())):
            key = parent, name
            if sources.get(key, 0) > 1:
                duplicates.append(f"duplicate TEXT on amd64 side: {name}")
            files = peers.get(key)
            if not files:
                continue
            matches.append({"symbol": name, "files": sorted(files)})
            if len(files) > 1 or next(iter(files.values())) > 1:
                details = ", ".join(f"{path} x{files[path]}" for path in sorted(files)[:4])
                duplicates.append(f"duplicate arm64-active TEXT in same package: {name} ({details})")
        if duplicates and entry["has_sibling_arm64"]:
            entry["has_sibling_arm64"] = False
            entry["sibling_unverified_reason"] = "sibling ambiguous: " + "; ".join(duplicates[:4])
        if matches and not entry["has_sibling_arm64"]:
            entry["arm64_text_candidates"] = matches


def _scan_asm_targets(
    project_root: Path,
    pending_asms: List[Tuple[Path, str, str]],
    by_dir: Dict[str, List[str]],
    go_info_by_dir: Dict[str, List[Tuple[str, List[str]]]],
    benchmarks_by_dir: Dict[str, List[str]],
    avo_pkg_dirs: set,
    sonic_native: bool,
    verdicts: Dict[str, str],
    active_map: Dict[str, Dict[str, bool]],
    failed_files: Dict[str, str],
    judged: bool,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[str]]:
    """把待扫描 .s 分流并做构建感知筛选：Sonic Native 作用域只登记大小。

    全部 `.s` 候选（含 amd64 文件名分量）按调用方提供的共享 go/build 判定结果逐文件
    标注 `amd64_active`/`arm64_active`：两端取提取器给出的真实探针布尔，错误与未返回
    一律记 None 不得当作 false。GOOS/GOARCH 后缀不匹配或 ignore 等约束导致本配置
    不生效的文件不再进入可迁移目标。同臂覆盖按证据核验：同目录 `_arm64` 对应文件
    必须在本 arm64 构建配置下真实生效，且其 TEXT 符号覆盖 amd64 侧目标符号；同名
    文件只有其他函数、被 ignore、判定失败或未判定都不得当作已覆盖。判定为 amd64
    只表示本次架构对（amd64 对 arm64）加中性对照下的候选，其他架构未验证。
    判定为目标（两端真实 (T,F)）且未获得已验证同臂的条目，按同目录包本地普通符号
    索引生成 `arm64_text_candidates` 供人工核对异名与拆分实现；候选一律不得当作已
    覆盖。已验证覆盖若遇源端或同包 arm64 生效文件重复定义同一普通 TEXT（含单文件
    重复），降级为未覆盖且原因明示歧义。
    """
    asm_files: List[Dict[str, Any]] = []
    sonic_native_asm_files: List[Dict[str, Any]] = []
    sources = UpstreamScan(project_root)
    for p, rel, rel_dir in pending_asms:
        if sonic_native and in_sonic_native_scope(rel):
            # Sonic Native 作用域只登记路径与大小：不读内容，也不进通用 Plan 9 汇编流程
            sonic_native_asm_files.append({"path": rel, "bytes": _file_size(p)})
            continue
        if sonic_native and _is_sonic_native_generated_head(_read_asm_head_lines(p)):
            # 生成头命中的 Sonic Native 汇编同样只登记路径与大小：只读头部 16 行，不读正文
            sonic_native_asm_files.append({"path": rel, "bytes": _file_size(p)})
            continue
        asm_files.append(
            scan_asm_file(
                p,
                rel,
                by_dir.get(rel_dir, []),
                go_info_by_dir.get(rel_dir, []),
                benchmarks_by_dir.get(rel_dir, []),
                pkg_has_avo=(rel_dir in avo_pkg_dirs),
                project_root=project_root,
                constraint_verdict=verdicts.get(rel),
                sources=sources,
                judged=judged,
            )
        )
    by_rel = {a["path"]: a for a in asm_files}
    for entry in asm_files:
        rel = entry["path"]
        # 两端布尔只信真实探针 Active；判定出错（reasons 命中）或未返回时记 None，
        # 不得当作 false（保守：宁可信其生效）。
        probe = active_map.get(rel)
        if probe is not None and rel not in failed_files:
            entry["amd64_active"] = probe.get("amd64")
            entry["arm64_active"] = probe.get("arm64")
        if amd64_target_state(entry) == "unverified":
            entry["arch_pending"] = True
    for entry in asm_files:
        # 判定为本配置不生效的文件无需核验同臂；未判定（缺 Go）按名义召回保留同臂配对。
        if entry["arch"] != "amd64" or entry.get("amd64_active") is False:
            continue
        name = Path(entry["path"]).name
        if not arch_filename_component(name, "amd64"):
            # 无分量文件按约束判定归属，没有名义同臂可谈
            continue
        arm_name = name.replace("_amd64", "_arm64")
        if arm_name == name:
            # 替换无变化：文件不能把自身当作 arm64 覆盖
            entry["sibling_unverified_reason"] = "filename has no arm64 counterpart"
            continue
        sibling_rel = str(Path(entry["path"]).parent / arm_name)
        sibling = by_rel.get(sibling_rel)
        if sibling is None:
            continue
        entry["sibling_arm64_file"] = sibling_rel
        amd_syms = entry.get("text_symbols") or []
        sib_syms = sibling.get("text_symbols") or []
        if not amd_syms:
            # 差集为空可能只是本端没有可见 TEXT 符号（空文件、注释吞没）：空集不构成覆盖证据
            entry["has_sibling_arm64"] = False
            entry["sibling_unverified_reason"] = (
                "sibling coverage unproven: no visible TEXT symbols on either side"
                if not sib_syms
                else "sibling coverage unproven: no visible TEXT symbols on amd64 side")
            continue
        missing = sorted(set(amd_syms) - set(sib_syms))
        if missing:
            # 同名文件缺少目标符号：其他函数不能证明目标已实现；超过 4 个时给出总数与省略数量
            shown = missing[:4]
            entry["has_sibling_arm64"] = False
            entry["sibling_unverified_reason"] = (
                f"sibling missing symbols: {len(missing)} total, showing {len(shown)} "
                f"({len(missing) - len(shown)} omitted; trace via text_symbols on both sides): "
                + ", ".join(shown))
            continue
        sibling_state = amd64_target_state(sibling)
        if sibling_state == "unverified" or sibling.get("arm64_active") is not True:
            entry["sibling_unverified_reason"] = (
                "sibling build activity unjudged (no go/build verdict)" if sibling_state == "unverified"
                else "sibling not active in this arm64 build")
            continue
        entry["has_sibling_arm64"] = True
    _record_arm64_candidates(asm_files)
    unconfirmed = [a["path"] for a in asm_files if a.get("arch_pending")]
    return asm_files, sonic_native_asm_files, unconfirmed


def _collect_c_and_upstream(
    tracked_rels: Optional[Set[str]],
    project_root: Path,
    asm_files: List[Dict[str, Any]],
    raw_c_cpp_files: List[Tuple[str, str]],
    cgo_files: List[Dict[str, Any]],
    sonic_native: bool,
) -> Dict[str, Any]:
    """归类 C/C++ 源：上游生成源、Sonic Native C、需适配清单与真正独立的 C/C++ 文件。"""
    cgo_dirs = {Path(c["path"]).parent.as_posix() for c in cgo_files}
    upstream_c_files: Set[str] = set()
    for a in asm_files:
        uc = a.get("upstream_c_sources") or a.get("upstream_c") or {}
        for cand in (uc.get("candidates") or []):
            if cand.get("file"):
                upstream_c_files.add(str(cand["file"]))
    for rel, _ in raw_c_cpp_files:
        if _has_ignore_tag_file(project_root / rel):
            upstream_c_files.add(rel)

    sonic_native_c_files: Set[str] = set()
    if sonic_native:
        for rel, rel_dir in raw_c_cpp_files:
            if rel_dir not in cgo_dirs and in_sonic_native_scope(rel):
                sonic_native_c_files.add(rel)

    # 含 x86 专属构造的 Sonic Native C 源需要源码级适配，阶段 3 决定是否委托 cpp-kunpeng-migration
    sonic_native_c_adapt_files: List[str] = []
    for rel in sorted(sonic_native_c_files):
        try:
            c_txt = (project_root / rel).read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        _, x86, inline = classify_c_source(project_root, project_root / rel, c_txt, tracked_rels)
        if x86 or inline:
            sonic_native_c_adapt_files.append(rel)

    standalone_cpp_files = [
        rel for rel, rel_dir in raw_c_cpp_files
        if rel_dir not in cgo_dirs and rel not in upstream_c_files and rel not in sonic_native_c_files
    ]
    return {
        "upstream_c_files": upstream_c_files,
        "sonic_native_c_files": sonic_native_c_files,
        "sonic_native_c_adapt_files": sonic_native_c_adapt_files,
        "standalone_cpp_files": standalone_cpp_files,
    }


def _asm_aggregates(asm_files: List[Dict[str, Any]]) -> Dict[str, Any]:
    """统计 amd64 汇编清单：准入按 `amd64_target_state` 两端三态集中判定。

    迁移对象 = 完整二值 (T,F)；历史名义 amd64 与部分字段条目是待确认候选
    （`is_amd64_recall_candidate`，保守计入缺失/可迁移口径并配 arch_pending 待确认），
    不得进入 required_targets 或 profile；其余完整二值（通用、纯 arm64、两端不生效）
    与非名义未知不计。`amd64_files` 保留 arch 名义计数仅作历史分母与诊断。
    """
    amd64_asms = [a for a in asm_files if a["arch"] == "amd64"]
    target_asms = [a for a in asm_files if amd64_target_state(a) == "target"]
    missing_pool = target_asms + [a for a in asm_files if is_amd64_recall_candidate(a)]
    missing_arm64_asms = [a for a in missing_pool if not a["has_sibling_arm64"]]
    actionable_amd64_asms = [a for a in missing_arm64_asms if a.get("kernel_kind") != "hw-probe"]
    simd_asms = [
        a for a in actionable_amd64_asms
        if any(t in ("SSE", "AVX2", "AVX512", "CRC32", "AES_CRYPTO") for t in (a.get("isa_tags") or []))
    ]
    return {
        "amd64_asms": amd64_asms,
        "target_asms": target_asms,
        "missing_arm64_asms": missing_arm64_asms,
        "actionable_amd64_asms": actionable_amd64_asms,
        "simd_asms": simd_asms,
        "total_amd64_lines": sum(a["lines"] for a in amd64_asms),
        "actionable_lines": sum(a["lines"] for a in actionable_amd64_asms),
    }


def _has_external_require(build_sys: Dict[str, Any]) -> bool:
    """判断项目 go.mod（含子模块）是否声明了外部 require。"""
    go_mods = build_sys.get("go_mods") or []
    if go_mods:
        if any(m.get("requires") for m in go_mods if isinstance(m, dict)):
            return True
    go_mod = build_sys.get("go_mod") or {}
    if isinstance(go_mod, dict) and (go_mod.get("requires") or int(go_mod.get("require_count") or 0) > 0):
        return True
    return False


def _collect_confirmation_blockers(
    confirmation_blockers: List[str],
    host: Optional[Dict[str, Any]],
    build_sys: Dict[str, Any],
    *,
    has_go_or_asm: bool,
    has_c_code: bool,
    ai_migration_required: bool,
    actionable_amd64_asms: List[Dict[str, Any]],
    avo_generators: List[Dict[str, Any]],
    sonic_native: bool,
    standalone_cpp_files: List[str],
    sonic_native_c_adapt_files: List[str],
    has_root_gomod: bool,
    has_root_gowork: bool,
    business_gomods: List[str],
    arch_unconfirmed: Optional[List[str]] = None,
    missing_arm64_accel_files: Optional[List[Dict[str, Any]]] = None,
) -> None:
    """收集需要用户确认的 blocker；只追加不删改，追加顺序即报告展示顺序。"""
    if arch_unconfirmed:
        # 缺 Go、工作目录不可用或约束判定失败时，候选文件须经重扫确认。
        confirmation_blockers.append("asm_arch_unconfirmed")
    if not has_go_or_asm:
        confirmation_blockers.append("no_go_sources")
    if host:
        host_arch = str(host.get("arch") or "").strip()
        if host_arch and host_arch not in ("aarch64", "arm64"):
            confirmation_blockers.append("non_arm64_host")
        tools = host.get("tools", {})
        go_bins = tools.get("go_installations") or []
        if not go_bins:
            confirmation_blockers.append("missing_go")
        else:
            required_go = required_go_version(build_sys)
            if required_go and not any(_go_satisfies(required_go, str(g.get("version", ""))) for g in go_bins):
                confirmation_blockers.append("missing_go_version")
        if (actionable_amd64_asms or bool(missing_arm64_accel_files)) and not tools.get("go_cpg"):
            confirmation_blockers.append("missing_go_cpg")
        if actionable_amd64_asms and not tools.get("clang_ready"):
            confirmation_blockers.append("missing_clang_toolchain")
        if sonic_native and not tools.get("asm2arm_ready"):
            confirmation_blockers.append("missing_asm2arm_toolchain")
        caps = host.get("capabilities") or {}
        if sonic_native and (
            caps.get("sve")
            or (host_arch and host_arch not in ("aarch64", "arm64"))
        ) and not caps.get("sve_vl_bytes"):
            confirmation_blockers.append("missing_sve_vl")
        # 阶段 5 跑 `go test` / `-race` 与 CGO 需要目标架构 C 编译器。
        if has_go_or_asm:
            is_arm_host = (not host_arch) or (host_arch in ("aarch64", "arm64"))
            if (is_arm_host and not tools.get("gcc")) or ((not is_arm_host) and not tools.get("aarch64_gcc")):
                confirmation_blockers.append("missing_c_compiler")
        if ai_migration_required and not tools.get("ai_migration"):
            confirmation_blockers.append("missing_ai_migration")
        primary_build = str(build_sys.get("primary") or "")
        if primary_build in ("bazel", "blade", "make") and not tools.get(primary_build):
            confirmation_blockers.append("missing_build_tool")
        if not tools.get("git"):
            confirmation_blockers.append("missing_git")
        if not tools.get("file"):
            confirmation_blockers.append("missing_file")
    if (standalone_cpp_files or sonic_native_c_adapt_files) and not ((host or {}).get("tools") or {}).get("cpp_migration_skill"):
        confirmation_blockers.append("missing_cpp_skill")
    if sonic_native_c_adapt_files:
        confirmation_blockers.append("native_c_delegation")
    if has_go_or_asm and not has_root_gomod and not has_root_gowork and len(business_gomods) >= 2:
        confirmation_blockers.append("multi_module_ambiguous")
    if has_c_code:
        confirmation_blockers.append("cgo_strategy_needed")
    if sonic_native or (actionable_amd64_asms and bool(avo_generators)):
        confirmation_blockers.append("generator_route_choice")
    gme = (host or {}).get("go_module_env") or {}
    if gme.get("mode") == "offline" and _has_external_require(build_sys):
        signals = gme.get("local_cache_signals") or {}
        has_local_provision = bool(build_sys.get("has_vendor")) or any(bool(v) for v in signals.values())
        if not has_local_provision:
            confirmation_blockers.append("missing_offline_gomodcache")


def _derive_routing(
    *,
    actionable_amd64_asms: List[Dict[str, Any]],
    amd64_count: int,
    total_amd64_lines: int,
    simd_count: int,
    actionable_lines: int,
    cgo_files: List[Dict[str, Any]],
    standalone_cpp_files: List[str],
    sonic_native_c_adapt_files: List[str],
    avo_generators: List[Dict[str, Any]],
    sonic_native: bool,
    ai_migration_required: bool,
    blockers: List[str],
) -> Dict[str, Any]:
    """派生推荐路线、arm64 汇编策略与 involved_routes，组装 routing 子树。"""
    has_avo_arm64 = any(g.get("has_arm64_capability") for g in avo_generators)
    # 存在任一可迁移 amd64 Plan 9 汇编时，必须做 ARM64 汇编迁移（无纯 Go 回退）。
    if sonic_native or (has_avo_arm64 and len(actionable_amd64_asms) > 0):
        recommended_track = "generator"
        track_reason = "Detected Sonic Native or avo generator with ARM64 codegen/lowering capability"
    elif actionable_amd64_asms:
        recommended_track = "perf-kernel"
        track_reason = (
            f"Detected {len(actionable_amd64_asms)} actionable amd64 Plan 9 asm file(s) "
            f"({actionable_lines} lines, {simd_count} with SIMD/crypto/CRC); mandatory ARM64 asm migration (no Go fallback)"
        )
    else:
        recommended_track = "lightweight"
        track_reason = (
            f"No actionable amd64 Plan 9 asm missing arm64 "
            f"({amd64_count} total amd64 asm file(s), {total_amd64_lines} lines)"
        )

    arm64_asm_policy = "mandatory-no-go-fallback" if actionable_amd64_asms else "none"
    involved_routes = build_involved_routes(
        load_route_tools(),
        actionable_amd64_asms=actionable_amd64_asms,
        actionable_lines=actionable_lines,
        simd_count=simd_count,
        cgo_files=cgo_files,
        standalone_cpp_files=standalone_cpp_files,
        sonic_native_c_adapt_files=sonic_native_c_adapt_files,
        avo_generators=avo_generators,
        sonic_native=sonic_native,
        blockers=blockers,
    )
    return {
        "recommended_track": recommended_track,
        "reason": track_reason,
        "involved_routes": involved_routes,
        "ai_migration_required": ai_migration_required,
        "has_actionable_amd64_asm": bool(actionable_amd64_asms),
        "actionable_amd64_asm_count": len(actionable_amd64_asms),
        "arm64_asm_policy": arm64_asm_policy,
        "requires_user_confirmation": bool(blockers),
        "confirmation_blockers": blockers,
    }


def _inspect_sonic_loader_dep(build_sys: Dict[str, Any], host: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """识别官方 sonic/loader 依赖及其切换评审需求；只读 go.mod 声明与本机登记，不读源码。

    上游模块名、配套仓库与子目录一律取自 tool-sources.json 的 unofficial_go_deps.sonic_loader，
    本脚本不硬编码任何第三方仓库名。已有 replace 视为已切换，不再要求评审。
    """
    source = (load_tool_sources().get("unofficial_go_deps") or {}).get("sonic_loader") or {}
    upstream = str(source.get("upstream_module") or "")
    tools = (host or {}).get("tools") or {}
    info: Dict[str, Any] = {
        "detected": False,
        "upstream_module": upstream,
        "gomod_path": "",
        "locked_version": "",
        "has_replace": False,
        "replace_target": "",
        "needs_switch_review": False,
        "default_repo": str(source.get("repo") or ""),
        "default_subpath": str(source.get("subpath") or ""),
        "local_loader_dir": str(tools.get("sonic_loader_dir") or ""),
        "local_loader_ready": bool(tools.get("sonic_loader_ready")),
    }
    if not upstream:
        return info
    for mod in build_sys.get("go_mods") or []:
        mod_path = str(mod.get("path") or "go.mod")
        for req in mod.get("requires") or []:
            if not isinstance(req, (list, tuple)) or not req or str(req[0]) != upstream:
                continue
            if not info["detected"]:
                info["detected"] = True
                info["gomod_path"] = mod_path
                info["locked_version"] = str(req[1] if len(req) > 1 else "")
        for line in mod.get("replaces") or []:
            left, sep, right = str(line).partition("=>")
            if sep and left.split()[:1] == [upstream]:
                info["has_replace"] = True
                info["replace_target"] = right.strip()
                if not info["gomod_path"]:
                    info["gomod_path"] = mod_path
    info["needs_switch_review"] = bool(info["detected"] and not info["has_replace"])
    return info


def _probe_third_party_dependencies(
    project_root: Path,
    work_dir: Optional[Path],
    go_bin: Optional[str],
    has_requires: bool,
) -> Dict[str, Any]:
    """只读探测第三方 Go 依赖的 arm64 可用性；无外部 require 或探测异常时降级为空并记错误摘要。"""
    empty: Dict[str, Any] = {
        "schema_version": 1, "checked_modules": 0, "counts": {}, "modules": [], "error": "",
    }
    if not has_requires:
        return empty
    try:
        import go_dep_probe

        result = go_dep_probe.probe_project_dependencies(project_root, work_dir=work_dir, go_bin=go_bin)
    except Exception as exc:  # 探针只读且非致命：任何失败都降级为空结果，摘要留给报告与排查
        return {**empty, "error": f"{type(exc).__name__}: {exc}"[:400]}
    if not isinstance(result, dict):
        return {**empty, "error": "go_dep_probe 返回非字典结果"}
    result.setdefault("error", "")
    return result


def scan_project(
    project_root: Path,
    host: Optional[Dict[str, Any]] = None,
    testdata_dirs: Optional[List[Path]] = None,
    work_dir: Optional[Path] = None,
    tags: str = "",
    go_version: str = "",
    amd64_level: int = 1,
    cgo: bool = False,
) -> Dict[str, Any]:
    """对项目做只读静态扫描，返回 preflight 文档的 project 子树（键顺序即 JSON 输出顺序）。

    `work_dir` 是约束判定提取器的构建工作目录（绝对路径，项目外）；缺省或不可用时
    判定进程不运行，全部 `.s` 候选进待确认，不静默当作无需迁移。
    `tags`/`go_version`/`amd64_level`/`cgo` 是判定的实际构建参数：默认按登记的 go_cpg
    工具链与空标签判定；传入实际参数即按其重算，实际取值记录在
    `plan9_asm.constraint_context`，与阶段 4 提取上下文不同时结论不可互相套用。
    """
    all_files, file_scope = walk_project_with_scope(project_root)
    total_bytes = sum(_file_size(p) for p in all_files if p.is_file() and not p.is_symlink())
    build_sys = detect_build_system(project_root, all_files, file_scope=file_scope)
    fs = _scan_project_files(project_root, all_files)
    build_sys["go_mods"] = fs["all_gomod_details"]
    _recompute_compat_go(host, build_sys)

    go_bin = _project_cfg_go((host or {}).get("tools") or {}, go_version)
    if work_dir is not None:
        work_dir = Path(os.path.abspath(work_dir))
    # 一次批量判定覆盖全部 .s 候选与带 import "C" 标记的 .go 候选，不按文件启动进程；
    # 提取器按同一来源构建并复用缓存。CGO 候选另按带 cgo 的实际两端重判一次：
    # `linux && cgo` 这类源在关闭 CGO 的探针里不会生效，必须按带 cgo 的目标两端判断。
    cgo_candidates = [str(c.get("path") or "") for c in fs["cgo_files"] if c.get("path")]
    # 把候选并入同批真实分类。最终清单只根据当前构建选择排除已适用的 ARM64 文件。
    accel_candidates = {item["path"] for item in fs["missing_arm64_accel_files"]}
    # Sonic Native 作用域 .s 不进约束判定：判定器绝不打开、读取或哈希这些文件。
    non_sonic_asms = [
        str(rel) for _, rel, _ in fs["pending_asms"]
        if not (fs["sonic_native"] and in_sonic_native_scope(rel))
    ]
    combined = sorted(set(non_sonic_asms) | set(cgo_candidates) | accel_candidates)
    outcome: Dict[str, Any] = {}
    if combined and go_bin and work_dir is not None:
        classify = _plan9_attr("classify_constraints")
        preparation_error = _plan9_attr("PreparationError")
        try:
            outcome = classify(project_root, work_dir, go_bin, combined,
                               tags=tags, go_version=go_version,
                               amd64_level=amd64_level, cgo=cgo)
        except (preparation_error, OSError, ValueError, subprocess.SubprocessError):
            outcome = {}
    verdicts: Dict[str, str] = outcome.get("verdicts") or {}
    active_map: Dict[str, Dict[str, bool]] = outcome.get("active") or {}
    failed_files: Dict[str, str] = outcome.get("reasons") or {}
    judged = bool(verdicts)
    accel_review = []
    for rec in fs["missing_arm64_accel_files"]:
        probe = active_map.get(rec["path"]) or {}
        if probe.get("arm64") is True:
            continue
        accel_review.append({**rec, "amd64_active": probe.get("amd64"), "arm64_active": probe.get("arm64")})
    cgo_probe: Dict[str, Any] = {"classified": False}
    if cgo_candidates and go_bin and work_dir is not None:
        classify = _plan9_attr("classify_constraints")
        preparation_error = _plan9_attr("PreparationError")
        try:
            cgo_outcome = classify(project_root, work_dir, go_bin, sorted(cgo_candidates),
                                   tags=tags, go_version=go_version,
                                   amd64_level=amd64_level, cgo=True)
            cgo_probe = {"classified": bool(cgo_outcome.get("active")),
                         "context": cgo_outcome.get("context") or {},
                         "active": cgo_outcome.get("active") or {},
                         "failed_files": cgo_outcome.get("reasons") or {}}
        except (preparation_error, OSError, ValueError, subprocess.SubprocessError):
            cgo_probe = {"classified": False}
    judgment_context: Dict[str, Any] = {
        "go_bin": go_bin or "", "go_version": go_version or "", "tags": tags,
        "amd64_level": amd64_level, "cgo": cgo, "classified": judged,
        "cgo_probe": cgo_probe,
    }
    judgment_context.update(outcome.get("context") or {})
    asm_files, sonic_native_asm_files, arch_unconfirmed = _scan_asm_targets(
        project_root, fs["pending_asms"], fs["by_dir"], fs["go_info_by_dir"],
        fs["benchmarks_by_dir"], fs["avo_pkg_dirs"], fs["sonic_native"],
        verdicts=verdicts, active_map=active_map, failed_files=failed_files, judged=judged,
    )
    _check_probe_candidates(asm_files, project_root, work_dir, judgment_context)
    # CGO 按目标 linux/arm64 带 cgo 的真实探针布尔过滤：不生效（ignore、!arm64、
    # 其他 GOOS 等）的 import "C" 文件不再要求 CGO 工具；探针出错或未判定保守按
    # cgo 处理。非生效文件保留在可见清单；自定义标签等配置差异由 constraint_context
    # 标注待复核，可实参重扫。
    cgo_files: List[Dict[str, Any]] = []
    cgo_build_inactive_files: List[str] = []
    cgo_probe_active = cgo_probe.get("active") or {}
    cgo_probe_failed = cgo_probe.get("failed_files") or {}
    for entry in fs["cgo_files"]:
        rel = str(entry.get("path") or "")
        probe = cgo_probe_active.get(rel)
        if cgo_probe["classified"] and probe is not None and rel not in cgo_probe_failed \
                and probe.get("arm64") is False:
            cgo_build_inactive_files.append(rel)
        else:
            cgo_files.append(entry)
    tracked_rels = {p.relative_to(project_root).as_posix() for p in all_files} if file_scope == "git-tracked" else None
    cinfo = _collect_c_and_upstream(
        tracked_rels, project_root, asm_files, fs["raw_c_cpp_files"], cgo_files, fs["sonic_native"]
    )
    agg = _asm_aggregates(asm_files)
    has_go_or_asm = (fs["go_file_count"] > 0 or len(asm_files) > 0)
    has_c_code = bool(cgo_files) or bool(fs["gnu_asm_files"]) or (bool(cinfo["standalone_cpp_files"]) and has_go_or_asm)
    # Sonic Native 生成链里的 C 源同样是 C 代码：需要 AI Migration Tool 扫描，但不产生 CGO 策略决策
    ai_migration_required = has_c_code or bool(cinfo["sonic_native_c_files"])

    has_root_gomod = ("go.mod" in tracked_rels) if tracked_rels is not None else (project_root / "go.mod").is_file()
    has_root_gowork = ("go.work" in tracked_rels) if tracked_rels is not None else (project_root / "go.work").is_file()
    business_gomods = [m for m in fs["all_gomods"] if Path(m).parent.as_posix() not in fs["avo_gen_dirs"]]

    confirmation_blockers: List[str] = []
    _collect_confirmation_blockers(
        confirmation_blockers, host, build_sys,
        has_go_or_asm=has_go_or_asm, has_c_code=has_c_code,
        ai_migration_required=ai_migration_required,
        actionable_amd64_asms=agg["actionable_amd64_asms"],
        avo_generators=fs["avo_generators"], sonic_native=fs["sonic_native"],
        standalone_cpp_files=cinfo["standalone_cpp_files"],
        sonic_native_c_adapt_files=cinfo["sonic_native_c_adapt_files"],
        has_root_gomod=has_root_gomod, has_root_gowork=has_root_gowork,
        business_gomods=business_gomods,
        arch_unconfirmed=arch_unconfirmed,
        missing_arm64_accel_files=accel_review,
    )
    routing = _derive_routing(
        actionable_amd64_asms=agg["actionable_amd64_asms"],
        amd64_count=len(agg["amd64_asms"]), total_amd64_lines=agg["total_amd64_lines"],
        simd_count=len(agg["simd_asms"]), actionable_lines=agg["actionable_lines"],
        cgo_files=cgo_files, standalone_cpp_files=cinfo["standalone_cpp_files"],
        sonic_native_c_adapt_files=cinfo["sonic_native_c_adapt_files"],
        avo_generators=fs["avo_generators"], sonic_native=fs["sonic_native"],
        ai_migration_required=ai_migration_required, blockers=confirmation_blockers,
    )
    plan9_asm = {
        "total_files": len(asm_files),
        "amd64_files": len(agg["amd64_asms"]),
        "amd64_active_count": len(agg["target_asms"]),
        "missing_arm64_count": len(agg["missing_arm64_asms"]),
        "actionable_amd64_count": len(agg["actionable_amd64_asms"]),
        "simd_file_count": len(agg["simd_asms"]),
        "total_amd64_lines": agg["total_amd64_lines"],
        "arch_unconfirmed_files": sorted(arch_unconfirmed),
        "constraint_context": judgment_context,
        "files": asm_files,
        "sonic_native_asm_files": sorted(sonic_native_asm_files, key=lambda x: x["path"]),
    }
    return {
        "project_root": str(project_root),
        "file_scope": file_scope,
        "source_size_mb": round(total_bytes / (1024 * 1024), 2),
        "file_count": len(all_files),
        "go_file_count": fs["go_file_count"],
        "build_system": build_sys,
        "cgo": {
            "enabled": bool(cgo_files),
            "files": cgo_files,
            "build_inactive_files": cgo_build_inactive_files,
            "gnu_asm_files": fs["gnu_asm_files"],
            "standalone_cpp_files": cinfo["standalone_cpp_files"],
            "upstream_c_files": sorted(cinfo["upstream_c_files"]),
            "sonic_native_c_files": sorted(cinfo["sonic_native_c_files"]),
            "sonic_native_c_adapt_files": cinfo["sonic_native_c_adapt_files"],
        },
        "generators": {
            "avo": fs["avo_generators"],
            "sonic_native": fs["sonic_native"],
            "sonic_loader": _inspect_sonic_loader_dep(build_sys, host),
            **({"sonic_native_mode": _sonic_native_mode_info(
                fs["sonic_mode_evidence"] + _sonic_asm_mode_evidence(fs["pending_asms"])
            )} if fs["sonic_native"] else {}),
        },
        # 归属互斥：plan9_asm / avo_generated_asm 取自通用汇编清单，sonic_native_asm 取自
        # 只登记路径与大小的 Sonic Native 清单，两侧来源不相交。
        "file_ownership": {
            "plan9_asm": [a["path"] for a in agg["actionable_amd64_asms"] if a.get("generated_by") != "avo"],
            "avo_generated_asm": [a["path"] for a in agg["actionable_amd64_asms"] if a.get("generated_by") == "avo"],
            "sonic_native_asm": sorted(entry["path"] for entry in sonic_native_asm_files),
            "sonic_native_c": sorted(cinfo["sonic_native_c_files"]),
            "sonic_native_c_adapt": list(cinfo["sonic_native_c_adapt_files"]),
            "cgo_embedded": [str(entry.get("path") or "") for entry in cgo_files],
            "standalone_cpp": list(cinfo["standalone_cpp_files"]),
            "go_accel_tag": [rec["path"] for rec in accel_review],
        },
        "dependencies": {
            "third_party_probe": _probe_third_party_dependencies(
                project_root, work_dir, go_bin, _has_external_require(build_sys)
            ),
        },
        "vendor_binaries": fs["vendor_bins"],
        "plan9_asm": plan9_asm,
        "tests": scan_tests(project_root, testdata_dirs),
        "build_tags": {
            "detected_negative_tags": [nt for nt in NEGATIVE_TAGS if nt in fs["detected_neg_tags"]],
            "negative_fallback_files": fs["negative_tag_files"],
            "not_arm64_files": fs["not_arm64_files"],
            "bare_not_amd64_files": fs["not_amd64_fallback_files"],
            # 候选记录附两端 active 布尔（None=未分类待复核）；副本避免与负向标签等
            # 审计清单共享同一 dict 对象。
            "missing_arm64_accel_files": accel_review,
        },
        "routing": routing,
    }


def render_summary(doc: Dict[str, Any]) -> str:
    """渲染人类可读的预检摘要（写入 stderr）。"""
    host = doc["host"]
    proj = doc["project"]
    caps = host["capabilities"]
    route = proj["routing"]
    vl_disp = f"{caps['sve_vl_bytes']}B/{caps.get('sve_vl_bits') or '?'}b({caps.get('sve_vl_source') or '?'})" if caps.get("sve_vl_bytes") else "未知"
    lines = [
        "=== Preflight Summary ===",
        f"Host      : {host['arch']} | {host['cpu_model']} ({host['cpu_count']} CPUs) | Disk free: {host['disk_free_gb']} GB",
        f"ISA Caps  : ASIMD={caps['asimd']} SVE={caps['sve']}(VL={vl_disp}) SVE2={caps['sve2']} "
        f"CRC32={caps['crc32']} AES={caps['aes']} PMULL={caps['pmull']} LSE={caps['atomics_lse']} DotProd={caps['asimddp']}",
        f"Tools     : Go={len(host['tools']['go_installations'])} installed | "
        f"Clang={(host['tools'].get('clang') or {}).get('path') or 'MISSING'} | "
        f"objdump={host['tools'].get('objdump') or 'none'} | "
        f"AI-Migration={host['tools']['ai_migration'] or 'none'} | benchstat={host['tools']['benchstat'] or 'none'}",
        f"Go Env    : mode={((host.get('go_module_env') or {}).get('mode') or 'unknown')} | "
        f"GOPROXY={(((host.get('go_module_env') or {}).get('effective') or {}).get('goproxy') or '-')} | "
        f"GOMODCACHE={(((host.get('go_module_env') or {}).get('effective') or {}).get('gomodcache') or '-')}",
        f"Project   : {proj['build_system']['primary']} | {proj['source_size_mb']} MB | "
        f"CGO={proj['cgo']['enabled']} | avo={len(proj['generators']['avo'])} "
        f"(arm64_cap={sum(1 for g in proj['generators']['avo'] if g.get('has_arm64_capability'))}) | "
        f"amd64 .s={proj['plan9_asm']['amd64_files']} (missing arm64={proj['plan9_asm']['missing_arm64_count']}, "
        f"actionable={proj['plan9_asm']['actionable_amd64_count']}, SIMD={proj['plan9_asm']['simd_file_count']}, "
        f"lines={proj['plan9_asm']['total_amd64_lines']})",
        f"Track     : {route['recommended_track']} (ai_migration_required={route['ai_migration_required']}) | {route['reason']}",
        f"Policy    : {route['arm64_asm_policy']} | requires_user_confirmation={route['requires_user_confirmation']} | blockers={route['confirmation_blockers']}",
    ]
    return "\n".join(lines)


def _md_table(headers: List[str], rows: List[List[str]]) -> List[str]:
    """渲染 markdown 表格行（含表头与分隔行）。"""
    out = ["| " + " | ".join(headers) + " |", "| " + " | ".join("---" for _ in headers) + " |"]
    for row in rows:
        out.append("| " + " | ".join(str(c) for c in row) + " |")
    return out


def _go_satisfies(required: str, installed: str) -> bool:
    """判断已安装 Go 版本是否满足要求；任一侧无法解析时按满足处理（保守放行）。"""
    req = parse_go_semver(required)
    got = parse_go_semver(installed)
    if not req or not got:
        return True
    return got >= req


def _installed_go_versions(host: Dict[str, Any]) -> List[str]:
    """列出宿主机已检测到的全部 Go 版本字符串，用于待确认项文案。"""
    return [str(g.get("version", "")) for g in (host.get("tools", {}).get("go_installations") or [])]


PENDING_BLOCKERS = {
    "env_go_toolchain": "missing_go",
    "env_go_version": "missing_go_version",
    "env_go_cpg": "missing_go_cpg",
    "env_clang_toolchain": "missing_clang_toolchain",
    "env_asm2arm_toolchain": "missing_asm2arm_toolchain",
    "env_sve_vl": "missing_sve_vl",
    "env_c_compiler": "missing_c_compiler",
    "env_ai_migration": "missing_ai_migration",
    "env_build_tool": "missing_build_tool",
    "env_git": "missing_git",
    "env_file": "missing_file",
    "env_cpp_skill": "missing_cpp_skill",
    "env_go_proxy_offline": "missing_offline_gomodcache",
}


def build_involved_routes(
    matrix: Dict[str, Any],
    *,
    actionable_amd64_asms: List[Dict[str, Any]],
    actionable_lines: int,
    simd_count: int,
    cgo_files: List[Dict[str, Any]],
    standalone_cpp_files: List[str],
    sonic_native_c_adapt_files: Optional[List[str]] = None,
    avo_generators: List[Dict[str, Any]],
    sonic_native: bool,
    blockers: List[str],
) -> List[Dict[str, Any]]:
    """根据扫描证据派生项目涉及的迁移路线列表及每条路线的依据与工具映射。

    只做派生，不改变 blocker 判定：blocker 仍由各自的证据条件产生，这里把「涉及哪条路线、
    该路线缺什么工具、还差哪个阶段 3 决策」显式列出来，供安装计划与报告消费。
    """
    routes_spec = (matrix or {}).get("routes") or {}
    if not routes_spec:
        return []
    x86_intrinsics = sum(1 for c in cgo_files if c.get("has_x86_intrinsics"))
    inline_asm = sum(1 for c in cgo_files if c.get("has_inline_asm"))
    avo_arm64 = sum(1 for g in avo_generators if g.get("has_arm64_capability"))
    evidence: Dict[str, str] = {}
    if actionable_amd64_asms:
        evidence["plan9-asm"] = (
            f"{len(actionable_amd64_asms)} 个可迁移 amd64 .s（{actionable_lines} 行，"
            f"SIMD/crypto/CRC {simd_count} 个）"
        )
    if cgo_files:
        evidence["cgo-embedded"] = (
            f"{len(cgo_files)} 个 CGO 文件（x86 intrinsics {x86_intrinsics} 个，内联汇编 {inline_asm} 个）"
        )
    if standalone_cpp_files or sonic_native_c_adapt_files:
        cpp_parts: List[str] = []
        if standalone_cpp_files:
            cpp_parts.append(f"{len(standalone_cpp_files)} 个独立 C/C++ 文件")
        if sonic_native_c_adapt_files:
            cpp_parts.append(f"{len(sonic_native_c_adapt_files)} 个需源码级适配的 Sonic Native C 源")
        evidence["cpp-delegation"] = "、".join(cpp_parts)
    if avo_generators:
        evidence["generator-avo"] = f"{len(avo_generators)} 个 avo 生成器（具备 arm64 能力 {avo_arm64} 个）"
    if sonic_native:
        evidence["generator-sonic-native"] = "检测到 Sonic Native JIT/SL 配置"

    order = ("plan9-asm", "cgo-embedded", "cpp-delegation", "generator-avo", "generator-sonic-native")
    involved = [rid for rid in order if rid in evidence] or ["lightweight-only"]
    out: List[Dict[str, Any]] = []
    for rid in involved:
        spec = routes_spec.get(rid) or {}
        decision_blocker = str(spec.get("decision_blocker") or "")
        decision_blockers = [str(b) for b in (spec.get("decision_blockers") or [])]
        if decision_blocker and decision_blocker not in decision_blockers:
            decision_blockers.append(decision_blocker)
        out.append({
            "id": rid,
            "label": str(spec.get("label") or rid),
            "status": str(spec.get("status") or "candidate"),
            "evidence": evidence.get(rid, "无 Plan 9 可迁移汇编、无 C/C++、无生成器"),
            "tools": list(spec.get("tools") or []),
            "manual": list(spec.get("manual") or []),
            "blockers": [b for b in (spec.get("blockers") or []) if b in blockers],
            "decision": str(spec.get("decision") or ""),
            "decision_pending": any(b in blockers for b in decision_blockers),
        })
    return out


def load_install_report(work_dir: Optional[Path]) -> Dict[str, Any]:
    """读取阶段 1 自动安装报告；未安装过或文件损坏时返回空字典。"""
    if not work_dir:
        return {}
    return load_json_dict(work_dir / "reports" / INSTALL_REPORT_NAME)


def _install_actions_by_blocker(report: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """按 blocker 建立安装动作索引；同一 blocker 取首个出现的动作。"""
    out: Dict[str, Dict[str, Any]] = {}
    for action in report.get("actions") or []:
        if not isinstance(action, dict):
            continue
        for blocker in action.get("blockers") or []:
            out.setdefault(str(blocker), action)
    return out


def _apply_install_report(items: List[Dict[str, Any]], report: Dict[str, Any]) -> List[Dict[str, Any]]:
    """把自动安装结果折算进重扫后仍存在的待确认项。

    安装成功却仍被探测为缺失时，context 直接指出登记与 PATH 的排查方向；安装失败时把选项
    收敛为重试、提供路径或中止，阶段 1 不向用户提问。
    """
    by_blocker = _install_actions_by_blocker(report)
    if not by_blocker:
        return items
    for item in items:
        action = by_blocker.get(PENDING_BLOCKERS.get(str(item.get("id")), ""))
        if not action:
            continue
        tool = str(action.get("tool") or "该工具")
        status = str(action.get("status") or "")
        if status == "failed":
            item["options"] = [
                {"id": "retry_install", "label": f"排查后重试自动安装 {tool}"},
                {"id": "provide_path", "label": f"我提供已安装 {tool} 的绝对路径"},
                {"id": "abort", "label": "中止"},
            ]
            item["context"] = (
                f"阶段 1 已自动尝试安装 {tool}（{action.get('method') or '方式未记录'}）但失败："
                f"{action.get('reason') or '未记录原因'}。{item.get('context', '')}"
            )
        elif status in ("installed", "already_ready"):
            item["context"] = (
                f"阶段 1 已把 {tool} 安装到 {action.get('path') or action.get('target') or '未记录路径'}，"
                f"但重跑预检仍未探测到；先核对登记表键、PATH 与架构。{item.get('context', '')}"
            )
    return items


def _pending_item(
    item_id: str,
    category: str,
    question: str,
    options: List[Dict[str, str]],
    context: str,
) -> Dict[str, Any]:
    """构造一条待确认项字典；字段顺序即渲染与 JSON 的稳定顺序。"""
    return {
        "id": item_id,
        "category": category,
        "question": question,
        "options": options,
        "context": context,
    }


def _stage1_go_items(
    blockers: List[str],
    proj: Dict[str, Any],
    tools: Dict[str, Any],
    installed: List[str],
) -> List[Dict[str, Any]]:
    """生成 Go 工具链相关待确认项：完全缺失、版本不符与 CPG 提取器的 1.23 要求。"""
    items: List[Dict[str, Any]] = []
    if "missing_go" in blockers or not (tools.get("go_installations") or []):
        items.append(_pending_item(
            "env_go_toolchain", "环境检测",
            "目标机未检测到任何 Go 工具链，项目无法编译。如何处理？",
            [
                {"id": "install_required", "label": "安装项目要求的 Go 版本（推荐）"},
                {"id": "provide_path", "label": "我提供已安装 Go 的绝对路径"},
                {"id": "abort", "label": "中止"},
            ],
            "预检未在 PATH、/usr/local、/opt 或 /opt/kunpeng-migration 下发现 go 可执行文件",
        ))
    else:
        required = required_go_version(proj.get("build_system", {}) or {})
        if "missing_go_version" in blockers or (
            required and not any(_go_satisfies(required, v) for v in installed)
        ):
            items.append(_pending_item(
                "env_go_version", "环境检测",
                f"项目要求 Go {required}，已安装版本均低于该要求（{', '.join(installed) or '无'}）。如何处理？",
                [
                    {"id": "install_required", "label": f"安装 Go {required}（推荐）"},
                    {"id": "use_installed", "label": "使用已安装版本继续，风险由后续编译暴露"},
                    {"id": "abort", "label": "中止"},
                ],
                "go.mod 的 go/toolchain 指令决定最低版本，低于要求会在编译阶段失败；安装后需重跑预检刷新 PROJECT_GO",
            ))

    if "missing_go_cpg" in blockers:
        items.append(_pending_item(
            "env_go_cpg", "环境检测",
            f"plan9-cfg 提取器要求 Go >= 1.23，当前未检测到满足版本的 Go（已发现：{', '.join(installed) or '无'}）。如何处理？",
            [
                {"id": "install_go_cpg", "label": "安装 Go >= 1.23 到 /opt/kunpeng-migration/ 并登记 go_cpg（推荐）"},
                {"id": "provide_path", "label": "我提供本机已安装 Go >= 1.23 的绝对路径"},
                {"id": "abort", "label": "中止"},
            ],
            "存在可迁移 amd64 汇编或待复核的构建标签加速候选，"
            "阶段 4 运行 scripts/plan9-analysis/plan9_analyzer.py prepare 构建 CPG 提取器需要 Go >= 1.23",
        ))
    return items


def _stage1_chain_items(
    blockers: List[str],
    tools: Dict[str, Any],
) -> List[Dict[str, Any]]:
    """生成 Clang、Sonic Native 工具链与 SVE 向量长度三类待确认项。"""
    items: List[Dict[str, Any]] = []

    if "missing_clang_toolchain" in blockers:
        items.append(_pending_item(
            "env_clang_toolchain", "环境检测",
            "项目含可迁移 Plan 9 汇编，但未检测到 Clang 编译器（`c2plan9.py` 依赖标准 Clang 将 C 编译并转为 ARM64 Plan 9 汇编）。如何处理？",
            [
                {"id": "install_clang", "label": "安装系统 Clang（如 `apt install clang`，推荐）"},
                {"id": "provide_paths", "label": "我提供本机已安装 clang 的绝对路径"},
                {"id": "abort", "label": "中止"},
            ],
            "阶段 4 `c2plan9.py` 使用标准系统 Clang `--target=aarch64-linux-gnu` 编译标准算子/合成 C 代码并输出 ARM64 Plan 9 `.s`，不依赖定制 LLVM",
        ))

    if "missing_asm2arm_toolchain" in blockers:
        miss = ", ".join(tools.get("asm2arm_missing") or ["custom_llvm_clang", "asm2arm_tool", "link_ld"])
        setup_miss: List[str] = []
        if not tools.get("git"):
            setup_miss.append("git")
        ctx_parts = [
            "项目含 Sonic Native 专有链，需要 asm2arm_tool 与支持 `--go-frame` 的 clang；"
            "两者都由 asm2arm_tool/scripts/build_tool.sh 安装，本 Skill 不自行构建 LLVM"
        ]
        if setup_miss:
            ctx_parts.append(f"setup 还缺少依赖：{', '.join(setup_miss)}")
        if tools.get("registry_writable") is False:
            ctx_parts.append("/opt/kunpeng-migration 当前不可写，安装与登记需提权或改用可写 --tools-root")
        items.append(_pending_item(
            "env_asm2arm_toolchain", "环境检测",
            f"项目含 Sonic Native 入口，缺少 Sonic Native 编译工具链（缺失：{miss}）。如何处理？",
            [
                {"id": "run_setup", "label": "执行 asm2arm_build.py setup：克隆 asm2arm_tool 并跑 build_tool.sh 装依赖与 LLVM（推荐）"},
                {"id": "provide_paths", "label": "我提供本机已安装的定制 clang、asm2arm_tool 与 link.ld 绝对路径"},
                {"id": "skip_sonic_native", "label": "本次跳过 Sonic Native 作用域，仅处理其余 Go/CGO/手写汇编"},
                {"id": "abort", "label": "中止"},
            ],
            "；".join(ctx_parts),
        ))

    if "missing_sve_vl" in blockers:
        items.append(_pending_item(
            "env_sve_vl", "环境检测",
            "当前环境未读到机器 SVE 向量长度 (VL)，但 Sonic Native SVE 路径需目标 VL。目标鲲鹏机器的 SVE VL 是多少？",
            [
                {"id": "vl_32", "label": "32 字节（256-bit，鲲鹏 920B / 常见 256-bit SVE）"},
                {"id": "vl_16", "label": "16 字节（128-bit）"},
                {"id": "vl_64", "label": "64 字节（512-bit）"},
                {"id": "neon_only", "label": "目标机无 SVE 或仅评估 NEON/标量档"},
            ],
            "Sonic Native `asm2arm_tool` 编译 SVE 候选时需传入 `--vl=<bytes>`",
        ))
    return items


def _stage1_compiler_items(
    blockers: List[str],
    host: Dict[str, Any],
    proj: Dict[str, Any],
    tools: Dict[str, Any],
) -> List[Dict[str, Any]]:
    """生成 C 编译器与 AI Migration Tool 两类待确认项。"""
    items: List[Dict[str, Any]] = []
    if "missing_c_compiler" in blockers:
        host_arch = str(host.get("arch") or "").strip()
        need_cc = "gcc" if (not host_arch or host_arch in ("aarch64", "arm64")) else "aarch64-linux-gnu-gcc"
        items.append(_pending_item(
            "env_c_compiler", "环境检测",
            f"未检测到所需 C 编译器（{need_cc}）。如何处理？",
            [
                {"id": "install_gcc", "label": f"安装 {need_cc} 工具链（推荐）"},
                {"id": "provide_path", "label": "我提供编译器绝对路径或指定 CC"},
                {"id": "abort", "label": "中止"},
            ],
            "阶段 5 执行 `go test` / `-race`（Linux 上 `-race` 依赖 CGO 与 C 编译器）需要目标架构 C 编译器",
        ))

    if "missing_ai_migration" in blockers or (
        proj.get("routing", {}).get("ai_migration_required") and not tools.get("ai_migration")
    ):
        items.append(_pending_item(
            "env_ai_migration", "环境检测",
            "项目含 CGO、独立 C/C++ 或 Sonic Native 生成链 C 源码，需要 AI Migration Tool 扫描，但未检测到 ai-migration。如何处理？",
            [
                {"id": "install_ai_migration", "label": "安装 AI Migration Tool（推荐）"},
                {"id": "skip_ai_migration", "label": "跳过扫描，仅按预检结果适配"},
                {"id": "abort", "label": "中止"},
            ],
            "扫描报告用于定位 CGO intrinsics、内联汇编与生成链 C 源码的架构相关问题；预检已扫登记表、/opt/kunpeng-migration/tools 与 PATH",
        ))
    return items


def _stage1_base_env_items(
    blockers: List[str],
    proj: Dict[str, Any],
) -> List[Dict[str, Any]]:
    """生成构建工具、git、file 与同级 C/C++ Skill 四类基础环境待确认项。"""
    items: List[Dict[str, Any]] = []

    if "missing_build_tool" in blockers:
        primary = str((proj.get("build_system") or {}).get("primary") or "")
        items.append(_pending_item(
            "env_build_tool", "环境检测",
            f"项目主构建系统为 {primary}，但未检测到 {primary} 可执行文件。如何处理？",
            [
                {"id": "install_build_tool", "label": f"安装 {primary} 并重跑预检（推荐）"},
                {"id": "provide_path", "label": f"我提供已安装 {primary} 的绝对路径"},
                {"id": "skip_build_tool", "label": f"确认不用 {primary}，仅按 go build 验证"},
                {"id": "abort", "label": "中止"},
            ],
            "构建系统工具缺失时阶段 4 基线构建与阶段 5 回归无法按项目原方式执行",
        ))

    if "missing_git" in blockers:
        items.append(_pending_item(
            "env_git", "环境检测",
            "未检测到 git，工作副本初始化与包级检查点都依赖它。如何处理？",
            [
                {"id": "install_git", "label": "安装 git（推荐）"},
                {"id": "provide_path", "label": "我提供 git 的绝对路径"},
                {"id": "abort", "label": "中止"},
            ],
            "migration_workspace.py init 用 git 建立工作副本，阶段 4 按包提交检查点；缺失时无法继续",
        ))

    if "missing_file" in blockers:
        items.append(_pending_item(
            "env_file", "环境检测",
            "未检测到 file 命令，vendor 预编译产物的架构识别会静默失效。如何处理？",
            [
                {"id": "install_file", "label": "安装 file（推荐）"},
                {"id": "skip_file", "label": "确认跳过，vendor 架构识别降级为人工核对"},
                {"id": "abort", "label": "中止"},
            ],
            "阶段 2 用 file 判定 vendor 二进制架构，阶段 3 切换依赖时校验产物架构；缺失时相关检查不报错但结果不可信",
        ))

    if "missing_offline_gomodcache" in blockers:
        items.append(_pending_item(
            "env_go_proxy_offline", "环境检测",
            "项目声明了外部 Go 模块依赖，但 Go 模块代理探针全部不可达且未发现本地缓存或 vendor。如何处理？",
            [
                {"id": "provide_goproxy", "label": "提供可达的内网或企业 Go 模块代理地址（推荐）"},
                {"id": "provide_gomodcache", "label": "提供已预下载的离线 gomodcache 目录路径"},
                {"id": "retry_after_network", "label": "恢复网络或放置离线缓存包后重跑阶段 1 预检"},
                {"id": "abort", "label": "中止"},
            ],
            "阶段 1 已按国内镜像与官方代理做只读 HEAD 探测；离线时需提供代理地址或预下载 gomodcache 目录，"
            "也可先放置离线缓存或恢复网络后重跑预检",
        ))

    if "missing_cpp_skill" in blockers:
        cpp_count = len((proj.get("cgo") or {}).get("standalone_cpp_files") or [])
        adapt_count = len((proj.get("cgo") or {}).get("sonic_native_c_adapt_files") or [])
        scope = f"{cpp_count} 个独立 C/C++ 文件"
        if adapt_count:
            scope += f"与 {adapt_count} 个需源码级适配的 Sonic Native C 源"
        items.append(_pending_item(
            "env_cpp_skill", "环境检测",
            f"项目含 {scope}，但同级目录未安装 cpp-kunpeng-migration Skill。如何处理？",
            [
                {"id": "install_cpp_skill", "label": "安装 cpp-kunpeng-migration 到同级目录（推荐）"},
                {"id": "skip_cpp_skill", "label": "不委托，由本 Skill 自行适配这些文件"},
                {"id": "abort", "label": "中止"},
            ],
            "委托适配要求 $SKILL_DIR/../cpp-kunpeng-migration/SKILL.md 存在；未安装时不得由 Agent 自行替代执行 C/C++ 扫描",
        ))
    return items


def build_stage1_pending(doc: Dict[str, Any], install_report: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    """把阶段 1 的 blocker 与磁盘水位转成待确认项，并折算自动安装报告的结果。"""
    host = doc.get("host", {})
    proj = doc.get("project", {})
    blockers = proj.get("routing", {}).get("confirmation_blockers", []) or []
    tools = host.get("tools", {}) or {}
    items: List[Dict[str, Any]] = []

    if "non_arm64_host" in blockers:
        items.append(_pending_item(
            "env_host_arch", "环境检测",
            f"当前主机架构为 {host.get('arch')}，不是鲲鹏 aarch64，无法做 ARM64 实测与 AI Migration Tool 扫描。如何处理？",
            [
                {"id": "switch_host", "label": "切换到鲲鹏主机执行（推荐）"},
                {"id": "static_only", "label": "仅做静态适配与交叉编译，不做运行验证"},
                {"id": "abort", "label": "中止"},
            ],
            "实测性能与门禁回归必须在 aarch64 目标机完成",
        ))

    installed = _installed_go_versions(host)  # 只算一次，供 Go 版本与 CPG 两类待确认项复用
    items.extend(_stage1_go_items(blockers, proj, tools, installed))
    items.extend(_asm_arch_unconfirmed_items(blockers, proj))
    need_gb = max(1.0, float(proj.get("source_size_mb", 0.0)) / 1024.0 * 5.0)
    free_gb = float(host.get("disk_free_gb", 0.0))
    items.extend(_stage1_chain_items(blockers, tools))
    items.extend(_stage1_compiler_items(blockers, host, proj, tools))
    items.extend(_stage1_base_env_items(blockers, proj))

    if free_gb < need_gb:
        items.append(_pending_item(
            "env_disk_space", "环境检测",
            f"项目源码 {proj.get('source_size_mb')} MB，估算需要 {need_gb:.1f} GB，工作分区可用 {free_gb} GB。如何处理？",
            [
                {"id": "relocate", "label": "改用空间充足的分区作为工作目录（推荐）"},
                {"id": "continue", "label": "继续执行，空间不足时再中止"},
                {"id": "abort", "label": "中止"},
            ],
            "副本、模块缓存、CGO 依赖与扫描产物合计约为源码体积的 5 倍",
        ))

    return _apply_install_report(items, install_report or {})


def _asm_arch_unconfirmed_items(blockers: List[str], proj: Dict[str, Any]) -> List[Dict[str, Any]]:
    """列出仍需判定 Linux/AMD64 与 Linux/ARM64 生效情况的候选。"""
    if "asm_arch_unconfirmed" not in blockers:
        return []
    files = (proj.get("plan9_asm") or {}).get("arch_unconfirmed_files") or []
    shown = "、".join(files[:5]) + ("…" if len(files) > 5 else "")
    return [_pending_item(
        "asm_arch_unconfirmed", "汇编判定",
        f"有 {len(files)} 个 Plan 9 汇编文件尚未判定在目标构建中是否生效"
        + (f"（{shown}）" if files else "")
        + "，其中可能包含需要迁移的 amd64 专属实现。如何处理？",
        [
            {"id": "install_go_cpg", "label": "安装并登记 Go >= 1.23 后重扫预检（推荐）"},
            {"id": "manual_fix_rescan", "label": "人工修复文件构建约束后重扫预检（重扫成功后本项消失）"},
        ],
        "架构归属用真实 go/build 上下文判定（判定为 amd64 仅覆盖本次 amd64 对 arm64 的架构对，"
        "其他架构未验证）；本项只能靠重扫成功解除，登记决策不能清空未知",
    )]


def _vendor_x86_items(proj: Dict[str, Any]) -> List[Dict[str, Any]]:
    """vendor 目录中 file 识别为 x86 的预编译产物逐个生成待确认项。"""
    items: List[Dict[str, Any]] = []
    for vb in proj.get("vendor_binaries", []) or []:
        info = str(vb.get("file_info", ""))
        if "x86-64" not in info and "x86_64" not in info:
            continue
        path = str(vb.get("path", ""))
        items.append(_pending_item(
            f"dep_vendor_binary_{slugify(path, fallback='item', lower=True)}", "依赖分析",
            f"预编译二进制 {path} 为 x86 架构，在鲲鹏上无法链接。如何处理？",
            [
                {"id": "replace_arm64", "label": "替换为 arm64 版本（推荐）"},
                {"id": "build_from_source", "label": "从源码编译 arm64 版本"},
                {"id": "remove", "label": "移除该预编译产物并改用源码依赖"},
            ],
            f"file 识别结果：{info}",
        ))
    return items


def _missing_replace_items(project_root: Path, proj: Dict[str, Any]) -> List[Dict[str, Any]]:
    """go.mod 本地 replace 指向不存在路径的声明逐条生成待确认项（按 id 去重）。"""
    items: List[Dict[str, Any]] = []
    seen_ids: Set[str] = set()
    go_mods = proj.get("build_system", {}).get("go_mods") or []
    mod_entries = (
        [(str(m.get("path") or "go.mod"), list(m.get("replaces") or [])) for m in go_mods]
        if go_mods
        else [("go.mod", list(proj.get("build_system", {}).get("go_mod", {}).get("replaces") or []))]
    )
    for mod_rel, replaces in mod_entries:
        mod_dir = (project_root / mod_rel).parent
        for line in replaces:
            rhs = line.split("=>")[-1].strip() if "=>" in line else ""
            if not rhs or not (rhs.startswith(".") or rhs.startswith("/") or rhs.startswith("..")):
                continue
            target = rhs.split()[0]
            cand = Path(target) if Path(target).is_absolute() else (mod_dir / target)
            if cand.exists():
                continue
            left = line.split("=>")[0].strip()
            item_id = f"dep_replace_missing_{slugify(mod_rel + '_' + left if mod_rel != 'go.mod' else left, fallback='item', lower=True)}"
            if item_id in seen_ids:
                continue
            seen_ids.add(item_id)
            where = f"{mod_rel} " if mod_rel != "go.mod" else ""
            items.append(_pending_item(
                item_id, "依赖分析",
                f"{where}将 {left} 替换到本地路径 {target}，该路径不存在。如何处理？",
                [
                    {"id": "provide_path", "label": "我提供该依赖在本地的实际路径（推荐）"},
                    {"id": "drop_replace", "label": "移除该 replace，改用上游模块"},
                    {"id": "abort", "label": "中止"},
                ],
                "本地 replace 指向缺失路径时编译必然失败，需先确认依赖来源",
            ))
    return items


def _test_inputs(txt: str) -> tuple[str, List[str], bool]:
    """复用 Go 注释和字面量词法。按偏移关联 Join 的实参，避免在注释或原始字符串中找调用。"""
    literals = {}
    refs = []
    embedded = []

    def mask(match):
        token = match.group()
        if token.startswith(('"', '`')):
            value = token[1:-1]
            literals[match.start()] = value
            if "testdata" in value:
                refs.append(value)
        elif re.match(r"//go:embed[ \t]", token):
            start = match.start()
            if not txt[txt.rfind("\n", 0, start) + 1:start].strip():
                for pattern in re.findall(r'"(?:\\.|[^"\\])*"|[^\x60"\s]+|\x60[^\x60]*\x60', token[10:]):
                    value = pattern[1:-1] if pattern.startswith(('"', '`')) else pattern
                    embedded.append(value.removeprefix("all:"))
        # 一对一保留偏移和行号。用引号标记字符串的起始位置。
        first = '"' if match.start() in literals else " "
        return first + re.sub(r"[^\n]", " ", token[1:])

    code = _GO_COMMENT_OR_STR_RE.sub(mask, txt)
    argument = re.compile(r'\s*(")\s*([,)])')
    for call in re.finditer(r"\b(?:filepath|path)\s*\.\s*Join\s*\(", code):
        parts = []
        pos = call.end()
        while arg := argument.match(code, pos):
            if arg.start(1) not in literals:
                break
            parts.append(literals[arg.start(1)])
            if arg[2] == ")":
                break
            pos = arg.end()
        if parts and any("testdata" in part for part in parts):
            refs.append("/".join(parts))
    paths = []
    refs = [r for r in refs if "://" not in r and not re.search(r"\s", r)]
    for ref in refs + embedded:
        if re.search(r"(?:^|/)testdata(?:/|$)", ref):
            paths.append(ref.removeprefix("./"))
    return code, paths, "net/http" in literals.values()


def scan_tests(project_root: Path, testdata_dirs: Optional[List[Path]] = None) -> Dict[str, Any]:
    """盘点 `*_test.go` 用例并核对引用的 testdata 是否存在。

    工作副本只复制受版本控制文件，被忽略或需运行时下载的 testdata 不会进 `$WORK_DIR/source/<源码目录名>`：
    引用它的用例会 SKIP（门禁仍算通过），尝试下载的用例在离线环境会阻塞到 `go test -timeout`，
    表现为所有变体在同一用例超时。`testdata_dirs` 是用户指定的额外查找位置。
    """
    provided = [Path(d).expanduser() for d in (testdata_dirs or [])]
    provided_str = [str(d) for d in provided]
    all_files, _scope = walk_project_with_scope(project_root)

    test_files: List[str] = []
    test_funcs = 0
    bench_funcs = 0
    pkg_dirs: set = set()
    referenced: List[Dict[str, str]] = []
    network_tests: List[str] = []
    seen_refs: set = set()

    for p in all_files:
        if p.is_symlink() or not p.is_file() or not p.name.endswith("_test.go"):
            continue
        rel = p.relative_to(project_root).as_posix()
        if rel.startswith("vendor/") or "/vendor/" in f"/{rel}":
            continue
        try:
            txt = p.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        test_files.append(rel)
        pkg_dirs.add(p.parent.relative_to(project_root).as_posix())
        code, refs, has_http = _test_inputs(txt)
        test_funcs += len(re.findall(r"(?m)^[ \t]*func\s+Test\w*\s*\(", code))
        bench_funcs += len(re.findall(r"(?m)^[ \t]*func\s+Benchmark\w*\s*\(", code))
        if has_http or re.search(r'\bhttp\.(?:Get|Post|Head|NewRequest)\s*\(|\bnet\.Dial\b', code):
            network_tests.append(rel)

        for ref in refs:
            key = os.path.normpath(p.parent / ref)
            if key in seen_refs:
                continue
            seen_refs.add(key)
            if ref.rstrip("/").endswith("testdata"):
                kind = "dir"
            elif "%" in ref or "*" in ref:
                kind = "prefix"
            else:
                kind = "path"
            referenced.append({"path": ref, "test_file": rel, "kind": kind})

    def _static_prefix(ref: str) -> str:
        """去掉 `testdata/bench/%s` 或 `testdata/*` 引用中的变量部分。"""
        for sep in ("%", "*"):
            if sep in ref:
                ref = ref.split(sep, 1)[0]
        return ref.rstrip("/")

    def _resolve(ref: str, test_file: str, kind: str) -> Optional[str]:
        """Go 测试从包目录读取。显式 ../ 才能引用上层，额外目录仅匹配相对路径。"""
        probe = _static_prefix(ref) if kind == "prefix" else ref
        if not probe:
            return None
        pkg_dir = (project_root / test_file).parent
        candidate = Path(os.path.normpath(pkg_dir / probe))
        if Path(probe).is_absolute() or not candidate.is_relative_to(project_root):
            return None
        if candidate.exists():
            return str(candidate)
        relative = candidate.relative_to(project_root)
        suffix = None
        if "testdata" in relative.parts:
            suffix = Path(*relative.parts[relative.parts.index("testdata") + 1:])
        for d in provided:
            paths = [d / relative]
            if suffix is not None:
                paths.extend((d / "testdata" / suffix, d / suffix))
            for cand in paths:
                if cand.exists():
                    return str(cand)
        return None

    missing: List[Dict[str, str]] = []
    resolved_from_provided: List[Dict[str, str]] = []
    for item in referenced:
        hit = _resolve(item["path"], item["test_file"], item.get("kind", "path"))
        if hit is None:
            missing.append(item)
        elif provided and not Path(hit).is_relative_to(project_root):
            resolved_from_provided.append({"path": item["path"], "found": hit})

    return {
        "test_files": len(test_files),
        "test_funcs": test_funcs,
        "benchmark_funcs": bench_funcs,
        "packages": sorted(pkg_dirs),
        "referenced_testdata": referenced,
        "missing_testdata": missing,
        "provided_dirs": provided_str,
        "resolved_from_provided": resolved_from_provided,
        "network_tests": sorted(network_tests),
    }


def _stage2_scope_items(blockers: List[str], proj: Dict[str, Any]) -> List[Dict[str, Any]]:
    """生成生成器路线、CGO 策略与多模块范围三类范围决策待确认项。

    生成器路线按实际检测到的生成器类型组装：纯 Sonic Native 不提供会丢目标的 skill-builtin，
    官方 avo 默认走 skill-builtin，两者并存时逐项写明作用域边界。
    """
    items: List[Dict[str, Any]] = []
    if "generator_route_choice" in blockers:
        gens = proj.get("generators") or {}
        sonic = bool(gens.get("sonic_native"))
        avo = bool(gens.get("avo"))
        if sonic and not avo:
            question = "项目含 Sonic Native 生成链。生成器产物走哪条路线？"
            options = [
                {"id": "sonic-native", "label": "保留 Sonic Native 原配置，由 asm2arm_tool 生成 ARM64 产物（推荐）"},
                {"id": "skip_sonic_native", "label": "本次跳过 Sonic Native 作用域，仅处理其余 Go/CGO/手写汇编"},
            ]
            context = (
                "纯 Sonic Native 项目不提供 Skill 内置算子路线：该选项会丢掉 Sonic Native 目标；"
                "Plan 9 算子流程绝不读取 Sonic Native 汇编"
            )
        elif avo and not sonic:
            question = "项目含 avo 生成器，且存在可迁移 amd64 汇编。生成器产物走哪条路线？"
            options = [
                {"id": "skill-builtin", "label": "统一由 Skill 匹配算子并与 c2plan9.py 编译为 Plan 9 ARM64（推荐，官方 avo 默认路线，含标量/NEON/SVE 优化）"},
                {"id": "avo", "label": "沿用项目自带且具备真实 ARM64 代码生成证据的 avo 重新生成"},
            ]
            context = (
                "官方 avo 默认走 skill-builtin；仅当项目自带 fork 有真实 ARM64 代码生成证据或用户显式指定时走 avo；"
                "选定后阶段 4 不得私自切换路径"
            )
        else:
            question = "项目同时含 avo 与 Sonic Native 生成器。生成器产物走哪条路线？"
            options = [
                {"id": "skill-builtin", "label": "仅对 avo 产物用 Skill 算子 + c2plan9.py 编译为 Plan 9 ARM64（推荐）"},
                {"id": "avo", "label": "仅对 avo 产物沿用项目自带 avo 重新生成"},
                {"id": "sonic-native", "label": "Sonic Native 作用域保留原配置，由 asm2arm_tool 生成"},
                {"id": "skip_sonic_native", "label": "本次跳过 Sonic Native 作用域，仅处理其余 Go/CGO/手写汇编"},
            ]
            context = (
                "skill-builtin 与 avo 只作用于 avo 产物，绝不读取 Sonic Native 汇编；"
                "Sonic Native 范围由 sonic-native 或 skip_sonic_native 决定"
            )
        items.append(_pending_item("dep_generator_route", "依赖分析", question, options, context))

    if "cgo_strategy_needed" in blockers:
        items.append(_pending_item(
            "dep_cgo_strategy", "依赖分析",
            "项目含 CGO、GNU 汇编或独立 C/C++ 源码。请依据构建范围及架构相关代码的实际检查结果选择适配方式。",
            [
                {"id": "neon", "label": "改写为 NEON intrinsics（推荐）"},
                {"id": "ksl", "label": "改用鲲鹏加速库 KSL"},
                {"id": "delegate", "label": "委托 cpp-kunpeng-migration 处理独立 C/C++"},
                {"id": "disable", "label": "关闭该 CGO SIMD 优化"},
                {"id": "keep", "label": "保持现状，仅修构建配置"},
            ],
            "CGO 侧决策与 Plan 9 汇编路线相互独立",
        ))

    if "multi_module_ambiguous" in blockers:
        items.append(_pending_item(
            "dep_multi_module", "依赖分析",
            "仓库根目录无 go.mod/go.work，但存在多个业务子模块。本次迁移范围是哪个？",
            [
                {"id": "all_modules", "label": "全部子模块（推荐）"},
                {"id": "single_module", "label": "仅指定子模块（请在回复中给出路径）"},
                {"id": "abort", "label": "中止"},
            ],
            "范围决定工作副本、门禁与补丁覆盖面",
        ))
    return items


def _stage2_delegation_items(blockers: List[str], proj: Dict[str, Any]) -> List[Dict[str, Any]]:
    """生成独立 C/C++ 委托与 Sonic Native C 源适配两类委托决策待确认项。"""
    items: List[Dict[str, Any]] = []
    if proj.get("cgo", {}).get("standalone_cpp_files"):
        files = proj["cgo"]["standalone_cpp_files"]
        items.append(_pending_item(
            "dep_standalone_cpp", "依赖分析",
            f"项目含 {len(files)} 个独立 C/C++ 源文件，需要委托 cpp-kunpeng-migration 适配。是否委托？",
            [
                {"id": "delegate", "label": "委托 cpp-kunpeng-migration（推荐）"},
                {"id": "skip", "label": "本次不迁移这些文件"},
            ],
            "独立 C/C++ 不得由 Go 主流程自行改造",
        ))

    adapt_files = (proj.get("cgo") or {}).get("sonic_native_c_adapt_files") or []
    if "native_c_delegation" in blockers and adapt_files:
        items.append(_pending_item(
            "dep_native_c_delegation", "依赖分析",
            (
                f"Sonic Native 生成链有 {len(adapt_files)} 个 C 源或其本地包含文件含 x86 特征或内联汇编，"
                "需要先做源码级适配。是否委托 cpp-kunpeng-migration？"
            ),
            [
                {"id": "delegate", "label": "委托 cpp-kunpeng-migration 适配后再喂 asm2arm（推荐）"},
                {"id": "skip", "label": "本次不迁移这些 kernel"},
            ],
            (
                "适配产物必须落回项目并满足 asm2arm 输入契约（freestanding 编译旗标、入口签名、栈深、"
                "SVE 档位需配套 SVE 源码），细则见 cpp-delegation.md"
            ),
        ))
    return items


def _stage2_test_items(proj: Dict[str, Any]) -> List[Dict[str, Any]]:
    """生成缺失 testdata 与联网测试两类测试相关待确认项。"""
    items: List[Dict[str, Any]] = []
    tests = proj.get("tests") or {}
    missing_td = tests.get("missing_testdata") or []
    if missing_td:
        sample = ", ".join(sorted({m.get("path", "") for m in missing_td})[:8])
        more = "" if len(missing_td) <= 8 else f" 等 {len(missing_td)} 项"
        items.append(_pending_item(
            "dep_testdata_missing", "依赖分析",
            f"测试引用了 {len(missing_td)} 个不存在的 testdata 路径（{sample}{more}）。如何处理？",
            [
                {"id": "provide_path", "label": "我提供 testdata 所在目录（用 --testdata-dir 重跑阶段 2）"},
                {"id": "download_official", "label": "按上游说明预置官方测试数据到工作副本"},
                {"id": "skip_testdata", "label": "确认跳过，接受相关用例 SKIP（覆盖率下降需在交付说明写明）"},
                {"id": "abort", "label": "中止"},
            ],
            (
                "工作副本只复制受版本控制文件，被忽略或需运行时下载的 testdata 不会进来：引用它的用例会 SKIP，"
                "门禁仍算通过；尝试下载的用例在离线环境会阻塞到 go test -timeout，表现为所有变体在同一用例超时。"
                "补齐的数据只能落在工作副本，导出补丁时需排除或说明"
            ),
        ))

    net_tests = tests.get("network_tests") or []
    if net_tests:
        items.append(_pending_item(
            "dep_test_network", "依赖分析",
            f"{len(net_tests)} 个测试文件会访问网络（如 {net_tests[0]}）。离线环境如何处理？",
            [
                {"id": "preprovision", "label": "预置所需数据或改用 --short 跳过（推荐）"},
                {"id": "allow_network", "label": "允许测试联网，接受离线环境下的超时风险"},
                {"id": "skip_network_tests", "label": "确认跳过这些用例"},
                {"id": "abort", "label": "中止"},
            ],
            "联网用例在离线或弱网环境会阻塞到 go test -timeout，导致同一用例在所有变体上超时，与内核实现无关",
        ))
    return items


SONIC_MODE_OPTION_LABELS = {
    "jit": "按 JIT 生成（机器码文本由 loader 在运行时装载）",
    "sl": "按 SL 生成（Plan 9 汇编静态链接）",
}


def _stage2_sonic_mode_items(proj: Dict[str, Any]) -> List[Dict[str, Any]]:
    """项目含 Sonic Native 生成链时生成 ARM64 产物模式待确认项；推荐值取源架构的原模式，另一种按例外列出。"""
    gens = proj.get("generators") or {}
    if not gens.get("sonic_native"):
        return []
    info = gens.get("sonic_native_mode") or {}
    original = str(info.get("original_mode") or "unknown")
    evidence = [str(x) for x in (info.get("jit_evidence") or [])] + [str(x) for x in (info.get("sl_evidence") or [])]
    shown = "、".join(evidence[:3]) + (" 等" if len(evidence) > 3 else "")
    tail = "若走 Sonic Native 路线，ARM64 产物按哪种模式生成？"
    exception = "例外：与源架构不同，须写明原因"
    if original in ("JIT", "SL"):
        keep, other = original.lower(), ("sl" if original == "JIT" else "jit")
        question = f"Sonic Native 入口在源架构上是 {original} 形态（证据：{shown}）。{tail}"
        options = [
            {"id": keep, "label": f"{SONIC_MODE_OPTION_LABELS[keep]}，与源架构一致（推荐）"},
            {"id": other, "label": f"{SONIC_MODE_OPTION_LABELS[other]}，{exception}"},
        ]
    elif original == "mixed":
        question = f"Sonic Native 入口在源架构上同时有 JIT 与 SL 两种形态（证据：{shown}）。{tail}"
        options = [
            {"id": "per_entry", "label": "各入口保留源架构上各自的模式（推荐）"},
            {"id": "jit", "label": f"全部{SONIC_MODE_OPTION_LABELS['jit']}，{exception}"},
            {"id": "sl", "label": f"全部{SONIC_MODE_OPTION_LABELS['sl']}，{exception}"},
        ]
    else:
        question = f"没有找到 Sonic Native 入口在源架构上的形态证据。{tail}"
        options = [{"id": key, "label": label} for key, label in SONIC_MODE_OPTION_LABELS.items()]
        options.append({"id": "per_entry", "label": "各入口分别确定模式（两种形态并存时选）"})
    return [_pending_item(
        "dep_sonic_native_mode", "依赖分析", question, options,
        "JIT 指机器码文本加 loader 运行时装载（WrapGoC 绑定），不是类型 JIT 编译器；SL 指生成的 Plan 9 汇编静态链接。"
        "选定后构建、登记与门禁按此校验，阶段 4 不得自行改用另一种模式",
    )]


def _sonic_loader_switch_needed(proj: Dict[str, Any]) -> bool:
    """项目走 Sonic Native 且官方 sonic/loader 仍被锁定时需要 loader 切换评审。"""
    gens = proj.get("generators") or {}
    loader = gens.get("sonic_loader") or {}
    return bool(gens.get("sonic_native") and loader.get("needs_switch_review"))


def _stage2_sonic_loader_items(proj: Dict[str, Any]) -> List[Dict[str, Any]]:
    """官方 sonic/loader 仍被锁定且项目走 Sonic Native 时，生成 loader 切换待确认项。"""
    if not _sonic_loader_switch_needed(proj):
        return []
    loader = (proj.get("generators") or {}).get("sonic_loader") or {}
    local_dir = str(loader.get("local_loader_dir") or "")
    local_ready = bool(loader.get("local_loader_ready"))
    if local_dir:
        local_label = (
            f"改用本机 ARM64 loader 目录的本地 replace（{local_dir}"
            f"；{'已核对含 go.mod 与 arm64 文件' if local_ready else '尚未核对到 arm64 文件'}；补丁含本机路径）"
        )
    else:
        local_label = "改用本机 ARM64 loader 目录的本地 replace（补丁含本机路径；本机尚未登记 sonic_loader_dir）"
    upstream = str(loader.get("upstream_module") or "sonic/loader")
    repo = str(loader.get("default_repo") or "未配置配套仓库")
    subpath = str(loader.get("default_subpath") or "")
    return [_pending_item(
        "dep_sonic_loader_switch", "依赖分析",
        f"{loader.get('gomod_path') or 'go.mod'} 锁定 {upstream} {loader.get('locked_version') or ''}"
        "，该模块在 arm64 下不可用。是否切换到 ARM64 可用的配套 loader？",
        [
            {"id": "remote_replace_or_require", "label": f"改为指向配套仓库 {repo} 的 {subpath}（推荐，远端固定版本优先）"},
            {"id": "local_replace_loader", "label": local_label},
            {"id": "keep_locked_verified", "label": "保持当前锁定版本（已自行核实 arm64 可用）"},
            {"id": "fallback_sl_exception", "label": "不切换 loader，仅按 SL 模式生成"},
        ],
        "配套仓库与子目录取自 tool-sources.json；本地路径 replace 会带本机路径告警，交付时不可跨机复用；"
        "选「仅按 SL 模式生成」时 dep_sonic_native_mode 须同为 sl",
    )]


def _stage2_amd64_only_items(proj: Dict[str, Any], confirmed: List[Dict[str, str]]) -> List[Dict[str, Any]]:
    """只为 arm64 编译阻断且未被 loader 切换项或免检清单接管的模块生成待确认项。"""
    probe = (proj.get("dependencies") or {}).get("third_party_probe") or {}
    blocked = [m for m in (probe.get("modules") or []) if m.get("status") == "arm64-blocked"]
    if not blocked:
        return []
    loader = (proj.get("generators") or {}).get("sonic_loader") or {}
    loader_module = str(loader.get("upstream_module") or "")
    loader_handled = _sonic_loader_switch_needed(proj)
    confirmed_names = {str(entry.get("dep") or "") for entry in confirmed or []}
    pending = [
        m for m in blocked
        if not (loader_handled and str(m.get("module") or "") == loader_module)
        and str(m.get("module") or "") not in confirmed_names
    ]
    if not pending:
        return []
    names = sorted({str(m.get("module") or "") for m in pending})
    shown = "、".join(names[:8]) + (" 等" if len(names) > 8 else "")
    return [_pending_item(
        "dep_amd64_only_modules", "依赖分析",
        f"{len(pending)} 个外部 Go 依赖在 arm64 下无法编译（{shown}）。如何处理？",
        [
            {"id": "upgrade_arm64_version", "label": "升级到已支持 arm64 的上游版本（推荐）"},
            {"id": "replace_arm64_fork", "label": "改用提供 arm64 实现的 fork 或替代模块"},
            {"id": "defer_to_stage4", "label": "本次不迁移这些模块，阶段 4 仅处理其余范围"},
            {"id": "abort", "label": "中止"},
        ],
        "结论来自只读探测：go.mod 声明、已存在的本地源码目录与构建约束，未下载、未编译；"
        "arm64 退化为纯 Go 的依赖只给性能提示，不产生本项",
    )]


def build_stage2_pending(
    doc: Dict[str, Any],
    project_root: Path,
    confirmed: Optional[List[Dict[str, str]]] = None,
) -> List[Dict[str, Any]]:
    """把阶段 2 的依赖类证据转成待确认项（范围决策、产物模式、vendor、replace、loader、amd64 专属、委托与测试）。"""
    proj = doc.get("project", {})
    blockers = proj.get("routing", {}).get("confirmation_blockers", []) or []
    if confirmed is None:
        confirmed = load_layered_confirmed_list(None)
    items: List[Dict[str, Any]] = []
    items.extend(_stage2_scope_items(blockers, proj))
    items.extend(_stage2_sonic_mode_items(proj))
    items.extend(_vendor_x86_items(proj))
    items.extend(_missing_replace_items(project_root, proj))
    items.extend(_stage2_sonic_loader_items(proj))
    items.extend(_stage2_amd64_only_items(proj, confirmed))
    items.extend(_stage2_delegation_items(blockers, proj))
    items.extend(_stage2_test_items(proj))
    return items


def render_pending_items(items: List[Dict[str, Any]], stage_label: str) -> str:
    """把待确认项渲染成每项一个 fenced YAML 块的 markdown；无项时输出「无待确认项」。"""
    if not items:
        return f"# {stage_label} 待确认项\n\n无待确认项\n"
    lines = [f"# {stage_label} 待确认项", "", "每条待确认项一个 YAML 块，在阶段 3 统一提问。", ""]
    for item in items:
        lines.append("```yaml")
        lines.append(f"- id: {item['id']}")
        lines.append(f"  category: {item['category']}")
        lines.append(f"  question: {json.dumps(item['question'], ensure_ascii=False)}")
        lines.append("  options:")
        for opt in item["options"]:
            lines.append(f"    - id: {opt['id']}")
            lines.append(f"      label: {json.dumps(opt['label'], ensure_ascii=False)}")
        lines.append(f"  context: {json.dumps(item.get('context', ''), ensure_ascii=False)}")
        lines.append("```")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _extract_pending_blocks(text: str) -> List[Tuple[str, str]]:
    """从渲染文本提取全部待确认 YAML 块，返回 (id, 完整块) 列表。"""
    blocks: List[Tuple[str, str]] = []
    for m in re.finditer(r"```yaml\n(.*?)```", text, re.S):
        mid = re.search(r"(?m)^-\s*id:\s*(\S+)", m.group(1))
        if mid:
            blocks.append((mid.group(1).strip(), m.group(0)))
    return blocks


# 脚本自己会生成的待确认项 id；模型追加项不得与这些 id 重名。
GENERATED_PENDING_IDS = frozenset({
    "env_host_arch", "env_go_toolchain", "env_go_version", "env_go_cpg",
    "env_clang_toolchain", "env_asm2arm_toolchain", "env_sve_vl", "env_c_compiler", "env_ai_migration",
    "env_build_tool", "env_git", "env_file",
    "env_cpp_skill", "env_go_proxy_offline", "env_disk_space",
    "dep_generator_route", "dep_cgo_strategy", "dep_multi_module",
    "dep_standalone_cpp", "dep_native_c_delegation", "dep_testdata_missing", "dep_test_network",
    "dep_sonic_loader_switch", "dep_sonic_native_mode", "dep_amd64_only_modules",
    "asm_arch_unconfirmed",
})
GENERATED_PENDING_PREFIXES = ("dep_vendor_binary_", "dep_replace_missing_")


def _is_generated_pending_id(item_id: str) -> bool:
    """判断 id 是否属于脚本自身会生成的待确认项（模型追加项不得与之重名）。"""
    return item_id in GENERATED_PENDING_IDS or item_id.startswith(GENERATED_PENDING_PREFIXES)


def preserve_appended_pending(path: Path, text: str) -> str:
    """保留文件里模型手工追加、且本次渲染不再产出的 YAML 块，防止重跑预检后丢失记录。

    阶段 3 允许模型向两份 pending 文件追加同格式 YAML 块；重跑预检时若直接覆盖，
    `state_manager.py gate` 就不再要求这些追加项的决策，记录会静默丢失。
    脚本生成的项不保留：工具装好、testdata 补齐后对应项必须消失，否则阶段 5 仍会
    要求一个已经没有意义的决策。模型追加项的 id 不得与脚本生成项重名。
    """
    if not path.is_file():
        return text
    try:
        old = path.read_text(encoding="utf-8")
    except OSError:
        return text
    new_ids = {bid for bid, _ in _extract_pending_blocks(text)}
    kept = [
        block for bid, block in _extract_pending_blocks(old)
        if bid not in new_ids and not _is_generated_pending_id(bid)
    ]
    if not kept:
        return text
    return text.rstrip("\n") + "\n\n" + "\n\n".join(kept) + "\n"


def parse_confirmed_list(path: Path) -> List[Dict[str, str]]:
    """解析 kunpeng_confirmed.md 的 `## <依赖>` 表格为 ARM 适配记录。

    兼容原 4 列表格；可选第 5 列 `switch_kind`（version/replace/path）与第 6 列
    `trigger_mode`（blocked-only/perf-upgrade/all），缺省留空由渲染端回退。
    """
    if not path.is_file():
        return []
    entries: List[Dict[str, str]] = []
    name = ""
    for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        if line.startswith("## "):
            name = line[3:].strip()
            continue
        if not name or name.startswith("已确认依赖记录"):
            continue
        if not line.startswith("|"):
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) < 4 or cells[0] in ("ARM 适配分支/commit", "--------", "---"):
            continue
        if set(cells[0]) <= {"-"}:
            continue
        entries.append({
            "dep": name,
            "arm_ref": cells[0],
            "arm_url": cells[1],
            "source_project": cells[2],
            "note": cells[3],
            "switch_kind": cells[4] if len(cells) > 4 else "",
            "trigger_mode": cells[5] if len(cells) > 5 else "",
        })
    return entries


MACHINE_CONFIRMED_DEFAULT = Path("/opt/kunpeng-migration/kunpeng_confirmed.md")
BUILTIN_CONFIRMED_DEFAULT = _SCRIPT_DIR.parent / "dependency-analysis" / "assets" / "kunpeng_confirmed_builtin.md"


def load_layered_confirmed_list(
    task_confirmed: Optional[Path] = None,
    manifest_path: Path = MANIFEST_DEFAULT,
) -> List[Dict[str, str]]:
    """按 任务级 > 机器级 > Skill 内置基线 合并免检清单，按依赖名去重并标注 source_layer。

    机器级取登记表 `confirmed_deps`，未登记时回退默认共享路径；Skill 内置基线文件缺失时
    该层为空，不创建文件。
    """
    registered = load_json_dict(manifest_path).get("confirmed_deps")
    machine = (
        Path(str(registered).strip())
        if isinstance(registered, str) and str(registered).strip()
        else MACHINE_CONFIRMED_DEFAULT
    )
    layers: List[Tuple[str, Optional[Path]]] = [
        ("task", Path(task_confirmed) if task_confirmed else None),
        ("machine", machine),
        ("builtin", BUILTIN_CONFIRMED_DEFAULT),
    ]
    merged: List[Dict[str, str]] = []
    seen: Set[str] = set()
    for layer, path in layers:
        if path is None:
            continue
        for entry in parse_confirmed_list(path):
            dep = str(entry.get("dep") or "")
            if not dep or dep in seen:
                continue
            seen.add(dep)
            merged.append({**entry, "source_layer": layer})
    return merged


def _switch_req_map(proj: Dict[str, Any], project_root: Path) -> Dict[str, str]:
    """收集全部 go.mod 的精确 require 映射；预检文档缺 go_mods 时回退读根 go.mod。"""
    req_map: Dict[str, str] = {}
    for mod in proj.get("build_system", {}).get("go_mods") or []:
        for req in mod.get("requires") or []:
            if isinstance(req, (list, tuple)) and req:
                req_map.setdefault(str(req[0]), str(req[1]) if len(req) > 1 else "")
    if not req_map:
        gomod = project_root / "go.mod"
        if gomod.is_file():
            try:
                for req_name, req_ver in _parse_gomod_text(gomod.read_text(encoding="utf-8", errors="ignore"))["requires"]:
                    req_map.setdefault(str(req_name), str(req_ver))
            except OSError:
                pass
    return req_map


def render_switch_list(doc: Dict[str, Any], project_root: Path, confirmed: List[Dict[str, str]]) -> str:
    """渲染阶段 2 待切换依赖清单：只列命中免检清单且确实出现在项目中的依赖。

    Go 模块路径（含 `/`）只按 go.mod 精确模块名匹配；非模块名（预编译库名等）在 vendor
    二进制路径与 CGO 源中按词边界匹配；trigger_mode 为 blocked-only 且探测已判 arm64-supported
    时跳过；来源层随来源项目一起标注。
    """
    proj = doc.get("project", {})
    req_map = _switch_req_map(proj, project_root)
    probe_status = {
        str(m.get("module") or ""): str(m.get("status") or "")
        for m in ((proj.get("dependencies") or {}).get("third_party_probe") or {}).get("modules") or []
    }

    text_parts: List[str] = [str(v.get("path", "")) for v in proj.get("vendor_binaries", []) or []]
    for item in (proj.get("cgo", {}).get("files") or [])[:50]:
        rel = item.get("path", "") if isinstance(item, dict) else str(item)
        if not rel:
            continue
        f = project_root / rel
        if f.is_file():
            try:
                text_parts.append(f.read_text(encoding="utf-8", errors="ignore"))
            except OSError:
                continue
    blob = "\n".join(text_parts)

    rows: List[List[str]] = []
    for entry in confirmed:
        dep = str(entry.get("dep") or "")
        if not dep:
            continue
        if "/" in dep:
            if dep not in req_map:
                continue
            current = req_map[dep] or "-"
        else:
            if not re.search(rf"\b{re.escape(dep)}\b", blob):
                continue
            current = "-"
        if str(entry.get("trigger_mode") or "") == "blocked-only" and probe_status.get(dep) == "arm64-supported":
            continue
        kind = str(entry.get("switch_kind") or "")
        if kind not in ("version", "replace", "path"):
            kind = "replace" if str(entry.get("arm_ref") or "") not in ("", "-", "—") else "path"
        source = f"{entry.get('source_project') or '-'} ({entry.get('source_layer') or 'task'})"
        rows.append([dep, entry.get("arm_ref", ""), entry.get("arm_url", ""), current, kind, source])

    lines = [
        "# 阶段 2 待切换依赖清单",
        "",
        "命中免检清单的依赖不生成待确认项，在阶段 3 逐项向用户确认后切换。",
        "",
    ]
    if rows:
        lines += _md_table(["依赖", "ARM 适配分支/commit", "ARM URL/路径", "当前引用", "切换方式", "来源项目"], rows)
    else:
        lines.append("无命中免检清单的依赖")
    lines.append("")
    return "\n".join(lines)


def _env_compile_dep_lines(
    tools: Dict[str, Any],
    build: Dict[str, Any],
    routes: List[Dict[str, Any]],
) -> List[str]:
    """渲染表三编译依赖状态；只给当前涉及路线需要的工具呈现完整状态，其余标注「本路线不需要」。"""
    make_ninja = ", ".join(p for p in (tools.get("make"), tools.get("ninja")) if p) or "缺失"
    matrix = load_route_tools()
    relevant: Set[str] = set((matrix.get("baseline") or {}).get("tools") or [])
    for route in routes:
        relevant.update(route.get("tools") or [])
        relevant.update(route.get("manual") or [])
    primary_build = str(build.get("primary") or "")

    def _need(key: str) -> str:
        """非当前路线所需工具的标注后缀。"""
        return "" if (not relevant or key in relevant) else "（本路线不需要）"

    def _need_build(name: str) -> str:
        """非主构建系统工具的标注后缀。"""
        return "" if (not primary_build or name == primary_build) else "（本路线不需要）"

    def _state(value: str, key: str) -> str:
        """拼接状态值与路线相关性标注。"""
        return f"{value}{_need(key)}"

    clang_disp = (
        f"{tools['clang']['path']} ({tools['clang'].get('version') or ''})"
        if isinstance(tools.get("clang"), dict) and tools["clang"].get("path")
        else "缺失"
    )
    gcc_disp = tools.get("gcc") or ("交叉编译器: " + tools["aarch64_gcc"] if tools.get("aarch64_gcc") else "缺失")
    return _md_table(
        ["工具", "状态"],
        [
            ["系统 Clang (c2plan9.py 用)", _state(clang_disp, "clang")],
            ["git", _state(tools.get("git") or "缺失", "git")],
            ["CMake (>=3.16)", tools.get("cmake") or "缺失"],
            ["C++ 编译器 (g++/clang++)", tools.get("cxx") or "缺失"],
            ["Make / Ninja", make_ninja],
            ["/opt/kunpeng-migration 写权限", "可写" if tools.get("registry_writable") else "只读（安装/登记需提权或换目录）"],
            ["GCC (CGO 编译用)", _state(gcc_disp, "c_compiler")],
            ["objdump / llvm-objdump", _state(tools.get("objdump") or "缺失", "objdump")],
            ["readelf", tools.get("readelf") or "缺失"],
            ["file", _state(tools.get("file") or "缺失（vendor 架构识别会失效）", "file")],
            ["bazel", f"{tools.get('bazel') or '缺失'}{_need_build('bazel')}"],
            ["blade", f"{tools.get('blade') or '缺失'}{_need_build('blade')}"],
            ["AI Migration Tool (ai-migration)", _state(tools.get("ai_migration") or "缺失", "ai_migration")],
            ["benchstat", f"{tools.get('benchstat') or '缺失'}（可选，--with-optional）"],
            ["Sonic Native 工具链 (asm2arm_tool)", _state(tools.get("asm2arm_tool") or "未配置", "asm2arm_toolchain")],
            ["同级 cpp-kunpeng-migration Skill", _state(tools.get("cpp_migration_skill") or "缺失", "cpp_skill")],
            ["Python", tools.get("python", "")],
        ],
    )


def _env_route_rows(routes: List[Dict[str, Any]]) -> List[List[str]]:
    """表六路线行：说明、状态、依据、自动安装工具、需用户提供、当前缺失与待决策标注。"""
    route_rows = []
    for route in routes:
        decision = str(route.get("decision") or "-")
        if route.get("decision_pending"):
            decision = f"{decision}（阶段 3 待确认）"
        route_rows.append([
            str(route.get("id") or ""),
            str(route.get("label") or ""),
            str(route.get("status") or ""),
            str(route.get("evidence") or ""),
            "、".join(route.get("tools") or []) or "-",
            "、".join(route.get("manual") or []) or "-",
            "、".join(route.get("blockers") or []) or "-",
            decision,
        ])
    return route_rows


def _env_install_rows(actions: List[Any]) -> List[List[str]]:
    """表七自动安装记录行；非 dict 条目跳过。"""
    rows = []
    for action in actions:
        if not isinstance(action, dict):
            continue
        reg = action.get("registry") or {}
        rows.append([
            str(action.get("tool") or ""),
            str(action.get("status") or ""),
            str(action.get("method") or "-"),
            str(action.get("path") or action.get("target") or "-"),
            str(action.get("version") or action.get("version_pinned") or "-"),
            "已登记" if reg.get("registered") else str(reg.get("reason") or "-"),
            str(action.get("reason") or "-"),
        ])
    return rows


def render_env_report(doc: Dict[str, Any], install_report: Optional[Dict[str, Any]] = None) -> str:
    """渲染阶段 1 环境检测报告 markdown（基础信息、Go 工具链、编译依赖、ISA 能力、构建系统、路线、安装记录）。"""
    host = doc.get("host", {})
    proj = doc.get("project", {})
    tools = host.get("tools", {}) or {}
    caps = host.get("capabilities", {}) or {}
    build = proj.get("build_system", {}) or {}

    lines = ["# 阶段 1 环境检测报告", "", f"- 生成时间：{now_iso()}", ""]
    lines += ["## 表一 环境基础信息", ""]
    scope = str(proj.get("file_scope") or "")
    scope_label = "Git 受控文件 (git-tracked)" if scope == "git-tracked" else ("目录遍历 (directory-walk)" if scope else "-")
    env_rows = [
        ["架构", host.get("arch", "")],
        ["CPU 型号", host.get("cpu_model", "")],
        ["CPU 核数", host.get("cpu_count", "")],
        ["操作系统", host.get("os", "")],
        ["内核", host.get("kernel", "")],
        ["工作分区可用空间 (GB)", host.get("disk_free_gb", "")],
        ["源码体积 (MB)", proj.get("source_size_mb", "")],
        ["源码扫描范围", scope_label],
    ]
    missing_reg = host.get("manifest_missing_keys") or []
    if missing_reg:
        env_rows.append(["登记表路径缺失或不可访问", ", ".join(missing_reg)])
    lines += _md_table(["项", "值"], env_rows)
    lines += ["", "## 表二 Go 工具链", ""]
    go_rows = [[g.get("path", ""), g.get("version", "")] for g in (tools.get("go_installations") or [])]
    lines += _md_table(["Go 路径", "版本"], go_rows or [["-", "未检测到 Go"]])
    go_cpg_disp = f"{tools.get('go_cpg')} ({tools.get('go_cpg_version')})" if tools.get("go_cpg") else "缺失（存在可迁移 .s 时需安装并登记 go_cpg）"
    gme = host.get("go_module_env") or {}
    gme_effective = gme.get("effective") or {}
    lines += [
        "",
        f"- 项目要求版本：{required_go_version(build) or '未声明'}",
        f"- CPG 提取器 Go (>= 1.23)：{go_cpg_disp}",
        f"- 兼容旧版 Go（满足 go.mod 的最旧版本）：{tools.get('compat_go') or '未检测到（将跳过旧版兼容构建校验）'}",
        f"- Go 模块代理模式：{gme.get('mode') or '未探测'}",
        f"- 生效 GOPROXY：{gme_effective.get('goproxy') or '-'}",
        f"- 共享 GOMODCACHE：{gme_effective.get('gomodcache') or '-'}",
        "",
        "## 表三 编译依赖状态",
        "",
    ]
    routes = (proj.get("routing", {}) or {}).get("involved_routes") or []
    lines += _env_compile_dep_lines(tools, build, routes)
    lines += ["", "## 表四 目标机指令集能力", ""]
    vl_str = f"{caps.get('sve_vl_bytes')} 字节 ({caps.get('sve_vl_bits') or '?'} bits, 来源: {caps.get('sve_vl_source') or 'unknown'})" if caps.get("sve_vl_bytes") else "未知"
    lines += _md_table(
        ["能力", "可用"],
        [[k, "是" if v else "否"] for k, v in caps.items() if k not in ("sve_vl_bytes", "sve_vl_bits", "sve_vl_source")]
        + [["SVE 向量长度 (VL)", vl_str]],
    )
    lines += ["", "## 表五 构建系统判定", ""]
    lines += _md_table(
        ["项", "值"],
        [
            ["主构建系统", build.get("primary", "")],
            ["封装层", ", ".join(build.get("wrappers", []) or []) or "-"],
            ["go.mod 模块", (build.get("go_mod") or {}).get("module", "")],
            ["require 数量", (build.get("go_mod") or {}).get("require_count", 0)],
            ["replace 数量", len((build.get("go_mod") or {}).get("replaces", []) or [])],
            ["vendor 目录", "有" if build.get("has_vendor") else "无"],
        ],
    )
    if routes:
        lines += ["", "## 表六 本次涉及的迁移路线", ""]
        lines += _md_table(
            ["路线", "说明", "状态", "依据", "自动安装工具", "需用户提供", "当前缺失", "待决策"],
            _env_route_rows(routes),
        )
    lines += ["", "环境就绪结论与待确认项见 `stage_1_pending_items.md`。", ""]
    actions = (install_report or {}).get("actions") or []
    if actions:
        lines += ["## 表七 阶段 1 自动安装记录", ""]
        lines += _md_table(["工具", "状态", "安装方式", "安装路径", "版本", "登记", "失败原因"], _env_install_rows(actions))
        lines += [""]
    return "\n".join(lines)


_PROBE_VERDICTS = {
    "arm64-blocked": "架构不匹配",
    "arm64-pure-go-fallback": "静态未见架构障碍（arm64 为纯 Go 回退）",
    "arm64-supported": "静态未见架构障碍",
}


def _probe_modules(proj: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """按模块名索引第三方依赖只读探测结果。"""
    probe = (proj.get("dependencies") or {}).get("third_party_probe") or {}
    return {
        str(m.get("module") or ""): m
        for m in (probe.get("modules") or []) if isinstance(m, dict)
    }


def _probe_verdict(entry: Dict[str, Any]) -> Tuple[str, str]:
    """把探测条目折算成 (静态结论, 证据)；未知档位返回空串，由调用方保留原结论与证据。"""
    verdict = _PROBE_VERDICTS.get(str(entry.get("status") or ""))
    if not verdict:
        return "", ""
    parts = [f"只读探测（来源 {entry.get('source_origin') or 'none'}）"]
    blocked = sorted(str(p) for p in (entry.get("blocked_packages") or []))
    fallback = sorted(str(p) for p in (entry.get("fallback_packages") or []))
    asm_files = entry.get("amd64_asm_files") or []
    if blocked:
        parts.append("阻断子包 " + ", ".join(blocked[:4]))
    if fallback:
        parts.append("纯 Go 回退子包 " + ", ".join(fallback[:4]))
    if asm_files:
        parts.append(f"amd64 专属汇编 {len(asm_files)} 个")
    return verdict, "；".join(parts)


def _dep_gomod_rows(
    project_root: Path,
    proj: Dict[str, Any],
    analysis: Optional[Dict[str, Any]],
) -> List[List[str]]:
    """第一节 go.mod 依赖行：优先外部分析结论，其次扫描到的 requires，最后兜底读根 go.mod。

    无外部分析结论时，按只读探测的四档结果自动填入结论与证据；未知档位保持未知待验证。
    """
    mod_rows: List[List[str]] = []
    for mod in (analysis or {}).get("modules", []) or []:
        mod_rows.append([
            mod.get("name", ""),
            mod.get("version", "-"),
            mod.get("verdict", "未知待验证"),
            mod.get("evidence", ""),
            mod.get("priority", "-"),
        ])
    if not mod_rows:
        probe_modules = _probe_modules(proj)

        def _row(req_name: str, req_ver: str, ev: str) -> List[str]:
            verdict, evidence = _probe_verdict(probe_modules.get(str(req_name)) or {})
            return [req_name, req_ver, verdict or "未知待验证", evidence or ev, "-"]

        go_mods = proj.get("build_system", {}).get("go_mods") or []
        if go_mods:
            for mod in go_mods:
                mpath = str(mod.get("path") or "go.mod")
                ev = f"仅读取 {mpath} 声明" if mpath != "go.mod" else "仅读取 go.mod 声明"
                for req_name, req_ver in (mod.get("requires") or []):
                    mod_rows.append(_row(req_name, req_ver, ev))
        else:
            gomod = project_root / "go.mod"
            if gomod.is_file():
                txt = gomod.read_text(encoding="utf-8", errors="ignore")
                for req_name, req_ver in _parse_gomod_text(txt)["requires"]:
                    mod_rows.append(_row(req_name, req_ver, "仅读取 go.mod 声明"))
    return mod_rows


def _dep_plan9_lines(proj: Dict[str, Any]) -> List[str]:
    """第三节 Plan 9 汇编清单表格与合成需求、Sonic Native 登记说明。"""
    asm_rows = []
    need_synth = 0
    for f in proj.get("plan9_asm", {}).get("files", []) or []:
        state = amd64_target_state(f)
        if state != "target" and not is_amd64_recall_candidate(f):
            continue
        uc = f.get("upstream_c_sources") or f.get("upstream_c") or {}
        uc_files = [str(c.get("file")) for c in (uc.get("candidates") or []) if c.get("file")]
        uc_cell = ", ".join(uc_files[:2]) if uc_files else "-"
        if (state == "target" and not f.get("has_sibling_arm64")
                and f.get("kernel_kind") != "hw-probe" and not f.get("has_go_fallback") and not uc_files):
            need_synth += 1
        cand_files = sorted({
            str(loc) for c in (f.get("arm64_text_candidates") or [])
            for loc in (c.get("files") or [])})
        if state == "unverified":
            sibling_cell = "待判定"
        elif f.get("has_sibling_arm64"):
            sibling_cell = "有"
        elif cand_files:
            sibling_cell = "候选待核 " + ", ".join(p.replace("|", "&#124;") for p in cand_files[:2])
            if len(cand_files) > 2:
                sibling_cell += f" 等 {len(cand_files)} 个，见 `preflight.json`"
        else:
            sibling_cell = "缺"
        asm_rows.append([
            f.get("path", ""),
            f.get("lines", 0),
            ", ".join(f.get("isa_tags") or []),
            sibling_cell,
            "有" if f.get("has_go_fallback") else "无",
            uc_cell,
            f.get("kernel_kind", ""),
            f.get("generated_by") or "-",
        ])
    lines = _md_table(
        ["文件", "行数", "ISA", "arm64 对应物", "纯 Go 回退", "上游 C 线索", "内核类型", "生成来源"],
        asm_rows or [["-", 0, "-", "-", "-", "-", "无 amd64 Plan 9 汇编", "-"]],
    )
    if need_synth:
        lines.append(
            f"- 其中 {need_synth} 个可迁移 `.s` 既无纯 Go 回退也无上游 C 线索，阶段 4 将结合三库资产与 briefs 合成 C 并经 `c2plan9.py` 编译。"
        )
    sn_asm = proj.get("plan9_asm", {}).get("sonic_native_asm_files") or []
    if sn_asm:
        lines.append(
            f"- 另有 {len(sn_asm)} 个 Sonic Native 作用域汇编只登记路径与大小（未读取内容），"
            "由阶段 4 `asm2arm_tool` 路线处理，不进三库算子与 `c2plan9.py` 流程。"
        )
    return lines


def _dep_test_lines(tests: Dict[str, Any]) -> List[str]:
    """第七节测试小节：统计表格与缺失、已解析、联网用例明细。"""
    lines = _md_table(
        ["项", "值"],
        [
            ["测试文件 (*_test.go)", tests.get("test_files", 0)],
            ["Test 函数", tests.get("test_funcs", 0)],
            ["Benchmark 函数", tests.get("benchmark_funcs", 0)],
            ["引用 testdata 的路径", len(tests.get("referenced_testdata") or [])],
            ["缺失的 testdata 路径", len(tests.get("missing_testdata") or [])],
            ["用户指定的 testdata 目录", ", ".join(tests.get("provided_dirs") or []) or "-"],
            ["会访问网络的测试文件", len(tests.get("network_tests") or [])],
        ],
    )
    missing_td = tests.get("missing_testdata") or []
    if missing_td:
        lines += ["", "缺失的 testdata（引用它的用例会 SKIP，或在离线环境阻塞到超时）：", ""]
        for m in missing_td[:20]:
            lines.append(f"- `{m.get('path')}`（{m.get('test_file')}）")
        if len(missing_td) > 20:
            lines.append(f"- 其余 {len(missing_td) - 20} 项见 `preflight.json` 的 `project.tests.missing_testdata`")
    resolved = tests.get("resolved_from_provided") or []
    if resolved:
        lines += ["", "已从用户指定目录解析：", ""]
        for r in resolved[:20]:
            lines.append(f"- `{r.get('path')}` → `{r.get('found')}`")
    net_tests = tests.get("network_tests") or []
    if net_tests:
        lines += ["", "会访问网络的测试文件（离线环境可能阻塞到 `go test -timeout`）：", ""]
        for rel in net_tests[:20]:
            lines.append(f"- `{rel}`")
    return lines


def render_dep_report(doc: Dict[str, Any], project_root: Path, analysis: Optional[Dict[str, Any]]) -> str:
    """渲染阶段 2 依赖分析报告 markdown（go.mod、CGO、Plan 9 汇编、vendor、构建标签、生成器、测试八节）。"""
    proj = doc.get("project", {})
    name = project_root.name
    lines = [f"# 阶段 2 依赖分析报告：{name}", "", "本报告仅基于静态证据，未执行任何编译、链接、代码生成或运行探针。", ""]

    lines += ["## 一、go.mod 依赖", ""]
    mod_rows = _dep_gomod_rows(project_root, proj, analysis)
    lines += _md_table(["模块", "版本", "静态结论", "证据", "优先级"], mod_rows or [["-", "-", "无外部模块依赖", "-", "-"]])
    for note in (analysis or {}).get("notes", []) or []:
        lines.append(f"- {note}")
    fallback_mods = sorted({
        str(m.get("module") or "") for m in _probe_modules(proj).values()
        if m.get("status") == "arm64-pure-go-fallback"
    })
    if fallback_mods:
        shown = "、".join(fallback_mods[:8]) + (" 等" if len(fallback_mods) > 8 else "")
        lines += [
            "",
            "### 纯 Go 回退性能优化提示",
            "",
            f"{len(fallback_mods)} 个依赖在 amd64 有汇编加速、arm64 退化为纯 Go（{shown}）。",
            "这类依赖不阻塞迁移，也不生成阶段 3 待确认项；如需性能对齐，可在阶段 4 评估补 ARM64 实现或换用带 arm64 汇编的版本。",
        ]

    lines += ["", "## 二、CGO 依赖与 x86 专属代码", ""]
    cgo = proj.get("cgo", {}) or {}
    cgo_paths = [c.get("path", "") if isinstance(c, dict) else str(c) for c in (cgo.get("files") or [])[:8]]
    lines += _md_table(
        ["项", "数量", "明细"],
        [
            ["CGO 文件", len(cgo.get("files") or []), ", ".join(p for p in cgo_paths if p) or "-"],
            ["GNU 汇编 (.S)", len(cgo.get("gnu_asm_files") or []), ", ".join((cgo.get("gnu_asm_files") or [])[:8]) or "-"],
            ["独立 C/C++", len(cgo.get("standalone_cpp_files") or []), ", ".join((cgo.get("standalone_cpp_files") or [])[:8]) or "-"],
        ],
    )
    if cgo.get("upstream_c_files") or cgo.get("sonic_native_c_files"):
        adapt_n = len(cgo.get("sonic_native_c_adapt_files") or [])
        note = (
            f"- 已排除 Plan 9 上游 C 生成源（{len(cgo.get('upstream_c_files') or [])}）与 "
            f"Sonic Native C（{len(cgo.get('sonic_native_c_files') or [])}），两者不计入独立 C/C++ 委托。"
        )
        if adapt_n:
            note += f"其中 {adapt_n} 个 Sonic Native C 源或其本地包含文件含 x86 特征或内联汇编，需核实源码级适配范围，见待确认项 `dep_native_c_delegation`。"
        lines.append(note)

    lines += ["", "## 三、Plan 9 汇编清单", ""]
    lines += _dep_plan9_lines(proj)

    lines += ["", "## 四、vendor 预编译二进制", ""]
    vb_rows = [[v.get("path", ""), v.get("file_info", "")] for v in proj.get("vendor_binaries", []) or []]
    lines += _md_table(["路径", "file 识别"], vb_rows or [["-", "无预编译二进制"]])

    lines += ["", "## 五、构建标签", ""]
    bt = proj.get("build_tags", {}) or {}
    lines += _md_table(
        ["类别", "数量", "示例"],
        [
            ["负向回退标签", len(bt.get("negative_fallback_files") or []), ", ".join(x.get("path", "") for x in (bt.get("negative_fallback_files") or [])[:5]) or "-"],
            ["!arm64 排除文件", len(bt.get("not_arm64_files") or []), ", ".join(x.get("path", "") for x in (bt.get("not_arm64_files") or [])[:5]) or "-"],
            ["裸 !amd64 兜底", len(bt.get("bare_not_amd64_files") or []), ", ".join(x.get("path", "") for x in (bt.get("bare_not_amd64_files") or [])[:5]) or "-"],
            ["加速标签复核候选", len(bt.get("missing_arm64_accel_files") or []), ", ".join(x.get("path", "") for x in (bt.get("missing_arm64_accel_files") or [])[:5]) or "-"],
        ],
    )

    lines += ["", "## 六、汇编生成器", ""]
    gens = proj.get("generators", {}) or {}
    gen_rows = [
        [g.get("path", ""), "有" if g.get("has_arm64_capability") else "无", g.get("note", "")]
        for g in (gens.get("avo") or [])
    ]
    if gens.get("sonic_native"):
        gen_rows.append(["Sonic Native", "未知", "Sonic Native 专属链"])
    lines += _md_table(["生成器", "arm64 生成能力", "备注"], gen_rows or [["-", "-", "未检测到生成器"]])

    tests = proj.get("tests") or {}
    lines += ["", "## 七、测试用例与 testdata", ""]
    lines += _dep_test_lines(tests)

    lines += ["", "## 八、待用户手动确认清单", "", "见 `stage_2_pending_items.md`；命中免检清单的依赖见 `stage_2_switch_list.md`。", ""]
    return "\n".join(lines)


def write_stage_reports(
    doc: Dict[str, Any],
    project_root: Path,
    work_dir: Path,
    stage: str,
    confirmed_path: Optional[Path],
    analysis_path: Optional[Path],
) -> List[str]:
    """把阶段 1/2 报告写入 <work-dir>/reports；pending 文件先经 preserve_appended_pending 合并历史追加项。"""
    reports = work_dir / "reports"
    reports.mkdir(parents=True, exist_ok=True)
    analysis: Optional[Dict[str, Any]] = load_json_dict(analysis_path) or None
    confirmed = load_layered_confirmed_list(confirmed_path)

    artifacts: Dict[Path, str] = {}
    install_report = load_install_report(work_dir)
    if stage in ("1", "all"):
        artifacts[reports / "environment_check_report.md"] = render_env_report(doc, install_report)
        artifacts[reports / "stage_1_pending_items.md"] = render_pending_items(
            build_stage1_pending(doc, install_report), "阶段 1"
        )
    if stage in ("2", "all"):
        artifacts[reports / "stage_2_pending_items.md"] = render_pending_items(
            build_stage2_pending(doc, project_root, confirmed), "阶段 2"
        )
        artifacts[reports / "stage_2_switch_list.md"] = render_switch_list(doc, project_root, confirmed)
        artifacts[reports / f"dependency_analysis_{project_root.name}.md"] = render_dep_report(doc, project_root, analysis)

    written: List[str] = []
    pending_paths = {
        reports / "stage_1_pending_items.md",
        reports / "stage_2_pending_items.md",
    }
    for path, text in artifacts.items():
        if path in pending_paths:
            text = preserve_appended_pending(path, text)
        path.write_text(text, encoding="utf-8")
        written.append(str(path))
    return written


def _build_parser() -> argparse.ArgumentParser:
    """注册 preflight_scan 的全部命令行参数。"""
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--project-root", required=True, type=Path)
    ap.add_argument("--work-dir", type=Path)
    ap.add_argument("--manifest", type=Path, default=MANIFEST_DEFAULT)
    ap.add_argument("--output", type=Path, help="Write JSON report to this path")
    ap.add_argument("--summary", action="store_true", help="Print human-readable summary to stderr")
    ap.add_argument("--from-json", type=Path, help="Reuse an existing preflight.json instead of rescanning")
    ap.add_argument(
        "--no-network-probe", action="store_true",
        help="Skip the Go module proxy HEAD probe (also set by KUNPENG_NO_NETWORK_PROBE=1)",
    )
    ap.add_argument(
        "--probe-timeout", type=float, default=None,
        help="Go module proxy HEAD probe timeout seconds (default: tool-sources.json probe_timeout_sec, overridable via KUNPENG_GOPROXY_PROBE_TIMEOUT)",
    )
    ap.add_argument("--stage-reports", choices=["1", "2", "all"], help="Render 阶段 1 / 阶段 2 markdown artifacts into <work-dir>/reports")
    ap.add_argument("--confirmed", type=Path, help="kunpeng_confirmed.md used to build stage_2_switch_list.md")
    ap.add_argument("--dep-analysis", type=Path, help="Optional JSON with per-module static verdicts for the 阶段 2 report")
    ap.add_argument(
        "--testdata-dir",
        type=Path,
        action="append",
        default=[],
        help="Extra directory to search for testdata referenced by tests (repeatable)",
    )
    # 汇编约束判定的实际构建参数：与 plan9-cfg analyze.py 同名同义，判定上下文
    # 记入 preflight JSON 的 plan9_asm.constraint_context 供阶段 4/5 核对。
    ap.add_argument("--tags", default="", help="effective project build tags, comma separated (asm constraint judgment context)")
    ap.add_argument("--go-version", help="target project Go version for go1.x build constraints (asm constraint judgment context)")
    ap.add_argument("--amd64-level", type=int, default=1, choices=range(1, 5), help="effective GOAMD64 level (asm constraint judgment context)")
    ap.add_argument("--cgo", action="store_true", help="project enables cgo (asm constraint judgment context)")
    return ap


def main() -> int:
    """命令行入口：扫描项目或复用既有 preflight 文档，按需落盘并渲染阶段报告。"""
    args = _build_parser().parse_args()

    project_root = args.project_root.resolve()
    if not project_root.is_dir():
        sys.stderr.write(f"preflight_scan: project root not found: {project_root}\n")
        return 2

    if args.stage_reports and not args.work_dir:
        sys.stderr.write("preflight_scan: --stage-reports requires --work-dir\n")
        return 2

    if args.from_json:
        try:
            doc = json.loads(args.from_json.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            sys.stderr.write(f"preflight_scan: cannot read --from-json {args.from_json}: {exc}\n")
            return 2
        if not isinstance(doc, dict) or not isinstance(doc.get("host"), dict) or not isinstance(doc.get("project"), dict):
            sys.stderr.write(f"preflight_scan: --from-json {args.from_json} 不是 preflight 文档（缺 host/project 对象）\n")
            return 2
    else:
        host = probe_host(
            args.manifest, args.work_dir,
            no_network_probe=args.no_network_probe, probe_timeout=args.probe_timeout,
        )
        doc = {
            "schema_version": 2,
            "host": host,
            "project": scan_project(project_root, host=host, testdata_dirs=args.testdata_dir,
                                    work_dir=args.work_dir, tags=args.tags,
                                    go_version=args.go_version or "",
                                    amd64_level=args.amd64_level, cgo=args.cgo),
        }

    if args.from_json and args.testdata_dir:
        # 阶段 2 用 --from-json 复用阶段 1 结果；用户补了 testdata 位置时只重算测试用例这一段。
        doc.setdefault("project", {})["tests"] = scan_tests(project_root, args.testdata_dir)

    text = json.dumps(doc, ensure_ascii=False, indent=2) + "\n"
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(text, encoding="utf-8")
    elif args.from_json and args.testdata_dir:
        # 重算后的测试用例结论要落盘，否则下一轮读到的还是旧结论。
        args.from_json.write_text(text, encoding="utf-8")
        sys.stderr.write(f"preflight_scan: updated tests section in {args.from_json}\n")
    elif not args.from_json:
        sys.stdout.write(text)

    if args.summary:
        sys.stderr.write(render_summary(doc) + "\n")

    if args.stage_reports:
        if args.stage_reports in ("2", "all") and not (args.confirmed and args.dep_analysis):
            reports_dir = args.work_dir / "reports"
            existing = [
                name for name in ("stage_2_switch_list.md", f"dependency_analysis_{project_root.name}.md")
                if (reports_dir / name).is_file()
            ]
            if existing:
                sys.stderr.write(
                    "preflight_scan: WARNING: 阶段 2 产物已存在，本次缺少 --confirmed/--dep-analysis，"
                    f"将覆盖 {', '.join(existing)}；阶段 3 刷新预检请改用 --stage-reports 1\n"
                )
        written = write_stage_reports(
            doc, project_root, args.work_dir, args.stage_reports, args.confirmed, args.dep_analysis
        )
        for path in written:
            sys.stderr.write(f"preflight_scan: wrote {path}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
