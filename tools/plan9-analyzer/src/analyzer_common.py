"""Standalone shared helpers for plan9-analyzer (pure Python 3.9+ stdlib)."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
from typing import Any, Dict, Iterable, Optional, Tuple, Union

TOOL_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = Path(__file__).resolve().parent
PLAN9_CFG_DIR = SRC_DIR / "plan9-cfg"
ANALYSIS_ASSETS_DIR = TOOL_ROOT / "assets" / "plan9-analysis"
KILL_GRACE_SEC = 5

_C_STYLE_TOKEN_RE = re.compile(
    r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|//[^\n]*|/\*[\s\S]*?(?:\*/|\Z)'
)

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

# ABI0 中实部在前、虚部在后，分量的大小和对齐复用标量布局。
GO_COMPLEX_COMPONENTS = {"complex64": "float32", "complex128": "float64"}


def ensure_import_paths() -> None:
    """Ensure standalone `src/` and `src/plan9-cfg/` are on `sys.path` without adding any external paths."""
    for entry in (str(PLAN9_CFG_DIR), str(SRC_DIR)):
        if entry not in sys.path:
            sys.path.insert(0, entry)


def isolated_go_environment() -> Dict[str, str]:
    """清除宿主 Go 构建设置，保留调用方设定的 Go 运行时资源限制。"""
    runtime_limits = {"GOMAXPROCS", "GOMEMLIMIT", "GOGC"}
    return {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("GO") or key in runtime_limits
    }


def amd64_target_state(entry: Dict[str, Any]) -> str:
    """两端真实三态的集中定义。"""
    if entry.get("arch_pending") is True or entry.get("constraint_verdict") == "unknown":
        return "unverified"
    amd64 = entry.get("amd64_active")
    arm64 = entry.get("arm64_active")
    if amd64 is True and arm64 is False:
        return "target"
    if type(amd64) is bool and type(arm64) is bool:
        return "not_target"
    return "unverified"


def arch_filename_component(name: str, arch: str) -> bool:
    """文件名按下划线分隔后是否含完整架构分量（对 `.s` 先去掉扩展名再判断）。"""
    stem = name[:-len(".s")] if name.endswith(".s") else name
    return arch in stem.split("_")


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


def align_up(offset: int, align: int) -> int:
    """按 2 的幂次对齐字节数向上取整偏移量。"""
    return (offset + align - 1) & ~(align - 1)


def go_abi_slot(typ: str) -> Optional[Tuple[int, int]]:
    """返回当前 Go ABI0 支持的单槽大小与对齐字节数。"""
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


def word_abi_types(view: Any, params: Any, results: Any) -> Optional[Tuple[Any, Any]]:
    """按已证明的整字布局逐槽核对 Go 声明。"""
    if (
        not isinstance(view, dict)
        or set(view) != {"name", "underlying", "package", "parameters", "abi_params", "results"}
        or any(
            not isinstance(view[k], str) or not view[k].isidentifier() or view[k] == "_"
            for k in ("name", "package")
        )
        or view["underlying"] not in ("uint", "uint64")
        or type(view["parameters"]) is not int
        or view["parameters"] != len(params)
        or not params
        or type(view["results"]) is not int
        or view["results"] not in (1, 2)
        or not isinstance(view["abi_params"], list)
        or len(view["abi_params"]) != len(params)
    ):
        return None
    name, abi = view["name"], view["abi_params"]
    declared = {"uint64": name, "[]uint64": "[]" + name, "uint": "uint"}
    if (
        results != [name] * view["results"]
        or any(not isinstance(t, str) or declared.get(t) != p for t, p in zip(abi, params))
    ):
        return None
    return abi, ["uint64"] * len(results)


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
) -> Tuple[int, str, str, bool]:
    """在独立进程组中执行命令；超时时强杀整组并按宽限期回收管道，防止孙进程挂死。"""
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


def strip_c_style_comments(text: str, *, mask_literals: bool = False) -> str:
    """处理 C 与 Plan 9 共用的注释、字符串和字符字面量，保留行号及词法间隔。"""
    def replace(match: re.Match) -> str:
        token = match.group(0)
        if mask_literals or token.startswith(("//", "/*")):
            return " " + "\n" * token.count("\n")
        return token

    return _C_STYLE_TOKEN_RE.sub(replace, text)


def tree_sha256(root: Path, suffixes: Iterable[str] = (".py", ".go", ".json")) -> str:
    """Compute a deterministic SHA-256 digest over tracked source/asset files under `root`."""
    base = Path(root).resolve()
    wanted = tuple(suffixes)
    digest = hashlib.sha256()
    if not base.is_dir():
        return digest.hexdigest()
    files = sorted(
        p for p in base.rglob("*")
        if p.is_file()
        and "__pycache__" not in p.parts
        and "vendor" not in p.parts
        and (not wanted or p.suffix in wanted)
    )
    for path in files:
        digest.update(path.relative_to(base).as_posix().encode("utf-8") + b"\0")
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()
