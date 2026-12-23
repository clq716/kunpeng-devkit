#!/usr/bin/env python3
"""阶段 1 自动修复安装：按 preflight.json 的缺失项下载、校验、安装并登记工具。

探测由 preflight_scan.py 完成（只读），本脚本只负责把「缺失或版本不符」的工具补齐：
下载 → 架构与校验和核对 → 安装到 /opt/kunpeng-migration/tools/<工具>/ → 跑真实命令验证 →
登记 /opt/kunpeng-migration/manifest.json。装不上的项不静默降级，写进
$WORK_DIR/reports/tool_install_report.json，由 preflight_scan.py 转成阶段 1 待确认项。

  tool_installer.py --work-dir WORK_DIR                       修复本次涉及路线缺失的全部可自动项
  tool_installer.py --work-dir WORK_DIR --dry-run             只输出计划，不下载不安装
  tool_installer.py --work-dir WORK_DIR --offline             不联网，只用 --offline-dir 里的预下载资产
  tool_installer.py --work-dir WORK_DIR --only go,ai_migration  只处理指定工具
  tool_installer.py --work-dir WORK_DIR --routes plan9-asm    只按指定路线规划（默认读 involved_routes）
  tool_installer.py --work-dir WORK_DIR --with-optional       额外安装可选工具（如 benchstat）

安装计划按路线生成：baseline 工具 + preflight.json 的 routing.involved_routes 对应路线所需工具，
路线到工具的映射在 environment-prepare/assets/route-tools.json；preflight.json 没有 involved_routes
时退回按 confirmation_blockers 规划。下载源、版本与真实资产名来自 tool-sources.json，按
internal > mirror > official 选取链接。Sonic Native 定制工具链与同级 cpp Skill 需要用户提供信息，
不在本脚本范围内。
Exit codes: 0 全部就绪或无事可做，1 存在安装失败项，2 参数或输入文件不可用。
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
from typing import Any, Dict, List, Optional, Set, Tuple

sys.dont_write_bytecode = True
_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

from script_common import (  # noqa: E402
    atomic_write_json,
    load_route_tools,
    now_iso,
    parse_go_semver,
    required_go_version,
)
import tool_registry as _registry  # noqa: E402  复用键白名单、校验与原子写盘

SOURCES_DEFAULT = Path(__file__).resolve().parent.parent / "environment-prepare" / "assets" / "tool-sources.json"
MANIFEST_DEFAULT = _registry.MANIFEST_DEFAULT
REPORT_NAME = "tool_install_report.json"

# blocker -> 工具 id。探测结论来自 preflight.json，本表只负责把结论映射到修复动作。
BLOCKER_TOOLS: Dict[str, List[str]] = {
    "missing_go": ["go"],
    "missing_go_version": ["go"],
    "missing_go_cpg": ["go"],
    "missing_clang_toolchain": ["clang", "objdump"],
    "missing_c_compiler": ["c_compiler"],
    "missing_ai_migration": ["ai_migration"],
    "missing_git": ["git"],
    "missing_file": ["file"],
}
BUILD_TOOL_IDS = {"bazel": "bazel", "blade": "blade", "make": "make"}
# 工具 id -> 会因它缺失而触发的 blocker；路线模式下据此判断某个工具是否真的需要安装。
TOOL_BLOCKERS: Dict[str, List[str]] = {
    "go": ["missing_go", "missing_go_version", "missing_go_cpg"],
    "clang": ["missing_clang_toolchain"],
    "objdump": ["missing_clang_toolchain"],
    "c_compiler": ["missing_c_compiler"],
    "git": ["missing_git"],
    "file": ["missing_file"],
    "ai_migration": ["missing_ai_migration"],
    "bazel": ["missing_build_tool"],
    "blade": ["missing_build_tool"],
    "make": ["missing_build_tool"],
}
# 需要用户提供信息或属于用户决策，阶段 1 不自动处理。
MANUAL_BLOCKERS = (
    "missing_asm2arm_toolchain", "missing_sve_vl", "non_arm64_host", "missing_cpp_skill",
    "multi_module_ambiguous", "cgo_strategy_needed", "generator_route_choice",
    "missing_offline_gomodcache",
)


class InstallError(Exception):
    """一次安装动作失败；消息直接进报告与待确认项 context。"""


def _run(cmd: List[str], timeout: int = 120, env: Optional[Dict[str, str]] = None) -> Tuple[int, str]:
    """执行单条安装或校验子命令，返回 `(退出码, 合并输出)`，捕获超时与 OSError。"""
    try:
        proc = subprocess.run(
            cmd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace", timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 1, f"{type(exc).__name__}: {exc}"
    return proc.returncode, (proc.stdout or "").strip()


def _semver(text: str) -> Optional[Tuple[int, int, int]]:
    """从版本号文本提取三段整数版本，复用公共解析逻辑。"""
    return parse_go_semver(text)


def _arch_key(host_arch: str) -> str:
    """将宿主机架构名归一化为 tool-sources.json 使用的键（aarch64 / x86_64）。"""
    arch = (host_arch or platform.machine()).lower()
    if arch in ("aarch64", "arm64"):
        return "aarch64"
    if arch in ("x86_64", "amd64"):
        return "x86_64"
    return arch


class Installer:
    """按 tool-sources.json 规格执行单工具下载、校验、安装、验证与机器级登记。"""

    def __init__(self, args: argparse.Namespace, sources: Dict[str, Any], preflight: Dict[str, Any]) -> None:
        """初始化安装器上下文（宿主机架构、工具目录、下载目录与 sudo 策略）。"""
        self.args = args
        self.sources = sources
        self.preflight = preflight
        self.host = preflight.get("host", {}) or {}
        self.project = preflight.get("project", {}) or {}
        self.tools = self.host.get("tools", {}) or {}
        self.arch = _arch_key(str(self.host.get("arch") or ""))
        self.tools_root = args.tools_root
        self.downloads = args.work_dir / "downloads"
        self.use_sudo = (not args.no_sudo) and os.geteuid() != 0 and shutil.which("sudo") is not None

    # ---------- 通用动作 ----------

    def _privileged(self, cmd: List[str], needs_root: bool) -> List[str]:
        """需要提权且允许使用非交互 sudo 时为命令添加 `sudo -n` 前缀。"""
        return (["sudo", "-n"] + cmd) if (needs_root and self.use_sudo) else cmd

    def _ensure_dir(self, path: Path, needs_root: bool = False) -> None:
        """确保目标安装目录存在；父目录无写权限时按策略使用 `sudo -n mkdir -p` 或报错。"""
        if path.is_dir():
            return
        parent = path
        while not parent.exists() and parent != parent.parent:
            parent = parent.parent
        if os.access(parent, os.W_OK):
            path.mkdir(parents=True, exist_ok=True)
            return
        if not self.use_sudo:
            raise InstallError(f"{parent} 不可写；用 sudo 重跑，或加 --no-sudo 并传可写的 --tools-root")
        rc, out = _run(["sudo", "-n", "mkdir", "-p", str(path)])
        if rc != 0:
            raise InstallError(f"无法创建 {path}：{out[-300:]}")

    def _download(self, url: str, dest: Path) -> None:
        """优先用 curl（其次 wget）带重试和超时下载资产到目标路径。"""
        dest.parent.mkdir(parents=True, exist_ok=True)
        if shutil.which("curl"):
            cmd = ["curl", "-fL", "--retry", str(self.args.retries), "--connect-timeout", "30", url, "-o", str(dest)]
        elif shutil.which("wget"):
            cmd = ["wget", "-q", "--tries", str(self.args.retries + 1), "--timeout", "30", "-O", str(dest), url]
        else:
            raise InstallError("系统未安装 curl 或 wget，无法自动下载")
        rc, out = _run(cmd, timeout=self.args.timeout)
        if rc != 0 or not dest.is_file():
            raise InstallError(f"下载失败 {url}：{out[-300:]}")

    def _checksum(self, archive: Path, spec: Dict[str, Any], asset: str, url_kind: str, fmt: Dict[str, str]) -> str:
        """核对下载文件的 SHA-256 校验和；清单固定值优先，其次下载伴随 `.sha256` 文件。"""
        pinned = (spec.get("sha256") or {}).get(asset)
        if pinned:
            expected, origin = pinned, "tool-sources.json"
        else:
            template = (spec.get("checksum_url") or {}).get(url_kind)
            if not template:
                return "unverified"
            sidecar = self.downloads / (asset + ".sha256")
            try:
                self._download(template.format(**fmt), sidecar)
            except InstallError:
                return "unverified"
            tokens = sidecar.read_text(encoding="utf-8", errors="ignore").split()
            if not tokens:
                raise InstallError(f"{asset} 校验和文件为空（{sidecar}）")
            expected, origin = tokens[0], str(sidecar)
        rc, out = _run(["sha256sum", str(archive)])
        if rc != 0:
            return "unverified"
        actual = out.split()[0] if out else ""
        if actual != expected:
            raise InstallError(f"{asset} 校验和不匹配（期望 {expected}，实际 {actual}，来源 {origin}）")
        return "ok"

    def _arch_check(self, exe: Path) -> str:
        """使用 `file` 检查安装后的 ELF 可执行文件是否与宿主机架构一致。"""
        if not shutil.which("file"):
            return "skipped"
        rc, out = _run(["file", "-b", str(exe)])
        if rc != 0:
            return "skipped"
        low = out.lower()
        want = "aarch64" if self.arch == "aarch64" else "x86-64"
        if want in low:
            return "ok"
        if "elf" not in low:
            return "skipped"
        raise InstallError(f"{exe} 架构与主机不符：{out[:160]}（期望 {want}）")

    def _verify(self, exe: Path, args: List[str]) -> str:
        """运行工具真实版本/探针命令验证可用性，返回首行输出。"""
        rc, out = _run([str(exe), *args], timeout=120)
        if rc != 0:
            raise InstallError(f"{exe} 验证失败（{' '.join(args)}）：{out[-300:]}")
        return out.splitlines()[0].strip() if out else ""

    def _register(self, key: Optional[str], path: Path) -> Dict[str, Any]:
        """将安装完成的工具路径写入机器级登记表 `manifest.json`，失败仅记原因不中断。"""
        if not key:
            return {"registered": False, "reason": "该工具无登记表键"}
        if key not in _registry.KEYS:
            return {"registered": False, "reason": f"登记表无 {key} 键"}
        try:
            doc = _registry.load_manifest(self.args.manifest)
            value = _registry.normalize(_registry.KEYS[key][0], str(path))
            if not _registry._apply_register(doc, key, value):
                return {"registered": True, "key": key, "value": value, "changed": False}
            doc.setdefault("schema_version", 1)
            backup = _registry.save_manifest(self.args.manifest, doc)
            return {"registered": True, "key": key, "value": value, "changed": True, "backup": backup}
        except _registry.RegistryError as exc:
            return {"registered": False, "reason": f"登记 {key} 失败：{exc}"}

    def _locate(self, spec: Dict[str, Any], target: Path) -> Path:
        """按 `verify.rel` 或 `verify.search` 在安装目录中定位目标可执行文件。"""
        verify = spec.get("verify") or {}
        if verify.get("rel"):
            return target / str(verify["rel"])
        if verify.get("search"):
            depth = int(verify.get("maxdepth") or 3)
            hits = [p for p in target.rglob(str(verify["search"])) if p.is_file() and len(p.relative_to(target).parts) <= depth]
            if not hits:
                raise InstallError(f"{target} 下未找到 {verify['search']} 可执行文件")
            return sorted(hits, key=lambda p: len(p.parts))[0]
        raise InstallError("tool-sources.json 缺少 verify.rel 或 verify.search")

    # ---------- 各类安装动作 ----------

    def _pick_url(self, spec: Dict[str, Any], fmt: Dict[str, str]) -> Tuple[str, str]:
        """按 `link_priority`（默认 internal > mirror > official）选择并渲染下载链接。"""
        urls = spec.get("urls") or {}
        for kind in self.sources.get("link_priority", ["internal", "mirror", "official"]):
            template = urls.get(kind)
            if template:
                return kind, template.format(**fmt)
        raise InstallError("tool-sources.json 未提供可用下载链接")

    def _pick_version(self, spec: Dict[str, Any], tool: str) -> str:
        """根据版本声明文件与最低 Go 约束从 tool-sources.json 中选定要安装的版本号。"""
        versions = [str(v) for v in (spec.get("versions") or [])]
        if not versions:
            raise InstallError("tool-sources.json 未提供可用版本")
        version_file = spec.get("version_file")
        if version_file and self.args.project_root:
            declared = self.args.project_root / str(version_file)
            if declared.is_file():
                want = declared.read_text(encoding="utf-8", errors="ignore").strip().lstrip("v")
                if want in versions:
                    return want
                raise InstallError(f"项目 {version_file} 要求 {want}，tool-sources.json 中没有该版本资产")
        if tool == "go":
            required = _semver(str(spec.get("min_version") or ""))
            project_req = _semver(self._required_go())
            if project_req and (not required or project_req > required):
                required = project_req
            ok = [v for v in versions if (_semver(v) or (0, 0, 0)) >= (required or (0, 0, 0))]
            if not ok:
                raise InstallError(
                    f"项目与提取器要求 Go >= {required}，tool-sources.json 仅有 {', '.join(versions)}；"
                    "请补充已核实的版本资产或手动安装"
                )
            return sorted(ok, key=lambda v: _semver(v) or (0, 0, 0))[0]
        return versions[0]

    def _required_go(self) -> str:
        """从 preflight 的项目构建系统信息中推导要求的最低 Go 版本。"""
        return required_go_version(self.project)

    def _asset(self, url: str) -> str:
        """从下载 URL 末尾提取资产文件名并还原空格转义。"""
        return url.rsplit("/", 1)[-1].replace("%20", " ")

    def _install_tarball(self, tool: str, spec: Dict[str, Any], version: str) -> Dict[str, Any]:
        """安装压缩包类工具：检查复用 → 下载/取离线包 → 校验和 → 解压 → 架构与运行验证 → 登记。"""
        arch = (spec.get("arch_map") or {}).get(self.arch)
        if not arch:
            raise InstallError(f"tool-sources.json 未提供 {self.arch} 架构的资产映射")
        fmt = {"version": version, "arch": arch, "arch_label": arch}
        target = self.tools_root / str(spec.get("install_dir") or tool).format(**fmt)
        kind, url = self._pick_url(spec, fmt)
        asset = self._asset(url)
        result: Dict[str, Any] = {"method": kind, "url": url, "asset": asset, "target": str(target)}

        if target.is_dir():
            try:
                exe = self._locate(spec, target)
                result.update(status="already_ready", path=str(exe), version=self._verify(exe, list(spec["verify"]["args"])))
                result["registry"] = self._register(spec.get("registry_key"), exe)
                return result
            except InstallError:
                pass

        if self.args.offline:
            archive = self.args.offline_dir / asset
            if not archive.is_file():
                raise InstallError(f"离线目录缺少 {asset}（{self.args.offline_dir}）")
            result["method"] = "offline"
        else:
            archive = self.downloads / asset
            if not archive.is_file():
                self._download(url, archive)
            result["checksum"] = self._checksum(archive, spec, asset, kind, fmt)

        self._ensure_dir(target)
        strip = int(spec.get("strip_components") or 0)
        cmd = ["tar", "-xzf", str(archive), "-C", str(target)]
        if strip:
            cmd.append(f"--strip-components={strip}")
        needs_root = not os.access(target, os.W_OK)
        rc, out = _run(self._privileged(cmd, needs_root), timeout=self.args.timeout)
        if rc != 0:
            raise InstallError(f"解压 {asset} 失败：{out[-300:]}")

        exe = self._locate(spec, target)
        result["arch_check"] = self._arch_check(exe)
        result.update(status="installed", path=str(exe), version=self._verify(exe, list(spec["verify"]["args"])))
        result["registry"] = self._register(spec.get("registry_key"), exe)
        return result

    def _install_binary(self, tool: str, spec: Dict[str, Any], version: str) -> Dict[str, Any]:
        """安装单文件二进制类工具并按配置创建可选软链接与登记项。"""
        arch = (spec.get("arch_map") or {}).get(self.arch)
        if not arch:
            raise InstallError(f"tool-sources.json 未提供 {self.arch} 架构的资产映射")
        fmt = {"version": version, "arch": arch, "arch_label": arch}
        target = self.tools_root / str(spec.get("install_dir") or tool).format(**fmt)
        exe = target / str((spec.get("verify") or {}).get("rel") or tool)
        kind, url = self._pick_url(spec, fmt)
        asset = self._asset(url)
        result: Dict[str, Any] = {"method": kind, "url": url, "asset": asset, "target": str(target)}

        if exe.is_file() and os.access(exe, os.X_OK):
            result.update(status="already_ready", path=str(exe), version=self._verify(exe, list(spec["verify"]["args"])))
        else:
            if self.args.offline:
                src = self.args.offline_dir / asset
                if not src.is_file():
                    raise InstallError(f"离线目录缺少 {asset}（{self.args.offline_dir}）")
                result["method"] = "offline"
                self._ensure_dir(target)
                shutil.copy2(src, exe)
            else:
                self._ensure_dir(target)
                self._download(url, exe)
                result["checksum"] = self._checksum(exe, spec, asset, kind, fmt)
            os.chmod(exe, 0o755)
            result["arch_check"] = self._arch_check(exe)
            result.update(status="installed", path=str(exe), version=self._verify(exe, list(spec["verify"]["args"])))

        link = spec.get("symlink")
        if link:
            link_path = Path(str(link["path"]))
            if link_path.is_symlink() or link_path.exists():
                result["symlink"] = f"{link_path} 已存在，未覆盖"
            else:
                rc, out = _run(self._privileged(["ln", "-sf", str(exe), str(link_path)], bool(link.get("requires_sudo"))))
                result["symlink"] = str(link_path) if rc == 0 else f"创建失败：{out[-200:]}"
        result["registry"] = self._register(spec.get("registry_key"), exe)
        return result

    def _package_manager(self) -> str:
        """检测宿主机可用的系统包管理器（dnf / yum / apt-get）。"""
        for name in ("dnf", "yum", "apt-get"):
            if shutil.which(name):
                return name
        raise InstallError("未检测到 dnf / yum / apt-get，无法自动安装系统包")

    def _install_package(self, tool: str, spec: Dict[str, Any]) -> Dict[str, Any]:
        """通过系统包管理器安装基础工具，验证命令存在后登记到 manifest。"""
        manager = self._package_manager()
        packages = spec.get("packages") or (spec.get("packages_by_arch") or {}).get(self.arch)
        if not packages:
            raise InstallError(f"tool-sources.json 未提供 {self.arch} 架构的系统包清单")
        names = packages.get(manager)
        if not names:
            raise InstallError(f"tool-sources.json 未提供 {manager} 的系统包清单")
        verify_cmd = (spec.get("verify") or {}).get("command") or (spec.get("verify_by_arch") or {}).get(self.arch)
        result: Dict[str, Any] = {"method": f"{manager}", "packages": names}

        if verify_cmd and shutil.which(verify_cmd[0]):
            result.update(status="already_ready", path=shutil.which(verify_cmd[0]) or "", version=self._verify(Path(verify_cmd[0]), verify_cmd[1:]))
        else:
            if self.args.offline:
                raise InstallError("离线模式不执行系统包安装；请用发行版离线源或手动安装 " + " ".join(names))
            cmd = [manager, "install", "-y", *names]
            rc, out = _run(self._privileged(cmd, True), timeout=self.args.timeout)
            if rc != 0:
                raise InstallError(f"{manager} 安装 {' '.join(names)} 失败：{out[-400:]}")
            if not verify_cmd or not shutil.which(verify_cmd[0]):
                raise InstallError(f"安装后仍未找到 {verify_cmd[0] if verify_cmd else tool}")
            result.update(status="installed", path=shutil.which(verify_cmd[0]) or "", version=self._verify(Path(verify_cmd[0]), verify_cmd[1:]))
        result["registry"] = self._register(spec.get("registry_key"), Path(result["path"])) if result.get("path") else {"registered": False, "reason": "未定位可执行文件"}
        return result

    def _install_pip_git(self, tool: str, spec: Dict[str, Any], version: str) -> Dict[str, Any]:
        """从指定 Git 分支克隆源码并用 pip3 安装工具（如 blade）。"""
        verify_cmd = (spec.get("verify") or {}).get("command")
        ready_rc, ready_out = _run(verify_cmd) if verify_cmd else (1, "")
        if ready_rc == 0:
            return {"status": "already_ready", "method": "pip_git", "version": ready_out.splitlines()[0]}
        if self.args.offline:
            raise InstallError("离线模式不执行源码安装；请预置可用的 blade 包")
        kind, url = self._pick_url(spec, {"version": version, "arch": self.arch, "arch_label": self.arch})
        clone = self.downloads / f"{tool}-src"
        if not clone.is_dir():
            rc, out = _run(["git", "clone", "--depth=1", "--branch", version, url, str(clone)], timeout=self.args.timeout)
            if rc != 0:
                raise InstallError(f"克隆 {url} 失败：{out[-300:]}")
        rc, out = _run(self._privileged(["pip3", "install", str(clone)], True), timeout=self.args.timeout)
        if rc != 0:
            raise InstallError(f"pip3 install {clone} 失败：{out[-300:]}")
        done_rc, done_out = _run(verify_cmd) if verify_cmd else (1, "")
        if done_rc != 0:
            raise InstallError("安装后验证命令未通过")
        return {"status": "installed", "method": f"pip_git({kind})", "url": url, "version": done_out.splitlines()[0]}

    def _install_go_tool(self, tool: str, spec: Dict[str, Any], version: str) -> Dict[str, Any]:
        """通过 `go install` 安装 Go 生态工具（如 benchstat）并写入工具目录。"""
        target = self.tools_root / str(spec.get("install_dir") or tool)
        exe = target / tool
        if exe.is_file() and os.access(exe, os.X_OK):
            return {"status": "already_ready", "method": "go_install", "path": str(exe), "version": self._verify(exe, list(spec["verify"]["args"]))}
        if self.args.offline:
            raise InstallError("离线模式不执行 go install；请预置 benchstat 二进制")
        go = shutil.which("go") or self.tools.get("go_cpg") or (self.tools.get("go_installations") or [{}])[0].get("path")
        if not go:
            raise InstallError("未找到可用的 Go，无法执行 go install")
        go_bin = str(Path(go) / "bin" / "go") if Path(go).is_dir() else str(go)
        self._ensure_dir(target)
        go_module_env = self.sources.get("go_module_env") or {}
        candidates = go_module_env.get("probe_candidates") or []
        first = candidates[0] if candidates and isinstance(candidates[0], dict) else {}
        goproxy = str(
            spec.get("goproxy")
            or first.get("goproxy")
            or "https://goproxy.cn|https://mirrors.aliyun.com/goproxy/|https://goproxy.io|direct"
        )
        gosumdb = str(spec.get("gosumdb") or first.get("gosumdb") or "sum.golang.google.cn")
        env = dict(os.environ)
        env.update(
            GOBIN=str(target), GOPROXY=goproxy, GOSUMDB=gosumdb, GOTOOLCHAIN="local", GOFLAGS="",
        )
        rc, out = _run([go_bin, "install", f"{spec['module']}@{version}"], timeout=self.args.timeout, env=env)
        if rc != 0 or not exe.is_file():
            raise InstallError(f"go install {spec['module']}@{version} 失败：{out[-300:]}")
        return {
            "status": "installed", "method": "go_install", "path": str(exe),
            "version": self._verify(exe, list(spec["verify"]["args"])),
            "registry": self._register(spec.get("registry_key"), exe),
        }

    def ensure_shared_gomodcache(self) -> Dict[str, Any]:
        """初始化机器级共享 Go 模块缓存目录；无权限或失败时记录回退，不阻断安装流程。"""
        override = getattr(self.args, "cache_root", None)
        configured = (self.sources.get("go_module_env") or {}).get("cache_root_default")
        cache_dir = Path(override) if override else Path(str(configured or "/opt/kunpeng-migration/cache/gomodcache"))
        if self.args.dry_run:
            return {"path": str(cache_dir), "status": "planned"}
        if cache_dir.is_dir() and os.access(cache_dir, os.W_OK | os.X_OK):
            return {"path": str(cache_dir), "status": "ready"}
        try:
            self._ensure_dir(cache_dir)
            if cache_dir.is_dir() and os.access(cache_dir, os.W_OK | os.X_OK):
                return {"path": str(cache_dir), "status": "created"}
            raise InstallError(f"{cache_dir} 对当前用户不可写")
        except (InstallError, OSError) as exc:
            return {
                "path": str(cache_dir),
                "status": "fallback",
                "reason": str(exc),
                "fallback": str(self.args.work_dir / "build" / "gomodcache"),
            }

    def execute(self, tool: str, spec: Dict[str, Any]) -> Dict[str, Any]:
        """按工具的 kind 分发安装动作；任何异常均转为 failed 记录写入报告，不抛 traceback。"""
        kind = str(spec.get("kind") or "")
        version = ""
        try:
            if kind in ("tarball", "binary", "pip_git", "go_install"):
                version = self._pick_version(spec, tool)
            if kind == "tarball":
                out = self._install_tarball(tool, spec, version)
            elif kind == "binary":
                out = self._install_binary(tool, spec, version)
            elif kind == "package":
                out = self._install_package(tool, spec)
            elif kind == "pip_git":
                out = self._install_pip_git(tool, spec, version)
            elif kind == "go_install":
                out = self._install_go_tool(tool, spec, version)
            else:
                raise InstallError(f"未知的安装类型 {kind}")
            out.setdefault("version_pinned", version)
            return out
        except Exception as exc:  # 任何单步失败都要落进报告，不能让整轮安装带 traceback 中止
            return {"status": "failed", "reason": f"{type(exc).__name__}: {exc}", "version_pinned": version}


def _resolve_tool(tool_id: str, matrix: Dict[str, Any], primary: str) -> Optional[str]:
    """解析路线矩阵中的工具别名（如 `go_cpg -> go`、`build_tool -> @primary`）。"""
    target = str((matrix.get("tool_aliases") or {}).get(tool_id, tool_id))
    if target == "@primary":
        return BUILD_TOOL_IDS.get(primary)
    return target


def _plan_from_routes(
    preflight: Dict[str, Any], sources: Dict[str, Any], args: argparse.Namespace, matrix: Dict[str, Any]
) -> Tuple[List[Dict[str, Any]], List[str], Dict[str, Any]]:
    """按路线矩阵裁剪安装计划，仅安装基线与当前涉及路线实际缺失的工具。"""
    project = preflight.get("project", {}) or {}
    routing = project.get("routing", {}) or {}
    blockers = [str(b) for b in (routing.get("confirmation_blockers") or [])]
    primary = str((project.get("build_system") or {}).get("primary") or "")
    tools_spec = sources.get("tools") or {}

    route_ids = list(args.routes) if args.routes else [str(r.get("id")) for r in (routing.get("involved_routes") or [])]
    routes_spec = matrix.get("routes") or {}
    wanted: Dict[str, List[str]] = {}
    covered: Set[str] = set()

    def _add(tool_id: str, reason: str) -> None:
        """将别名解析后的真实工具 id 及其引入来源登记到待规划集合。"""
        resolved = _resolve_tool(tool_id, matrix, primary)
        if resolved:
            wanted.setdefault(resolved, []).append(reason)

    baseline = matrix.get("baseline") or {}
    for tool_id in baseline.get("tools") or []:
        _add(str(tool_id), "baseline")
    covered.update(str(b) for b in (baseline.get("blockers") or []))
    for route_id in route_ids:
        spec = routes_spec.get(route_id) or {}
        for tool_id in spec.get("tools") or []:
            _add(str(tool_id), route_id)
        covered.update(str(b) for b in (spec.get("blockers") or []))
    if args.with_optional:
        for name, spec in (matrix.get("optional") or {}).items():
            _add(str(spec.get("tool") or name), "optional")

    actions: List[Dict[str, Any]] = []
    for tool, reasons in wanted.items():
        active = [b for b in TOOL_BLOCKERS.get(tool, []) if b in blockers]
        entry: Dict[str, Any] = {"tool": tool, "blockers": active, "routes": sorted(set(reasons))}
        if tool not in tools_spec:
            entry.update(status="skipped", reason="tool-sources.json 未定义该工具")
        elif args.only and tool not in args.only:
            entry.update(status="skipped", reason="不在 --only 范围内")
        elif not active:
            entry.update(status="skipped", reason="preflight 未报该工具缺失")
        else:
            entry["kind"] = tools_spec[tool].get("kind")
        actions.append(entry)

    manual = [b for b in blockers if b in MANUAL_BLOCKERS]
    meta = {
        "plan_source": "routes",
        "routes": route_ids,
        "uncovered_blockers": [b for b in blockers if b not in covered],
    }
    return actions, manual, meta


def plan_actions(
    preflight: Dict[str, Any], sources: Dict[str, Any], args: argparse.Namespace, matrix: Dict[str, Any]
) -> Tuple[List[Dict[str, Any]], List[str], Dict[str, Any]]:
    """生成工具安装动作列表；优先按路线矩阵规划，缺少路线信息时退回按 blocker 规划。"""
    if (matrix.get("routes") or {}) and (
        args.routes or ((preflight.get("project", {}) or {}).get("routing", {}) or {}).get("involved_routes")
    ):
        return _plan_from_routes(preflight, sources, args, matrix)

    project = preflight.get("project", {}) or {}
    routing = project.get("routing", {}) or {}
    blockers = [str(b) for b in (routing.get("confirmation_blockers") or [])]
    tools_spec = sources.get("tools") or {}

    wanted: Dict[str, List[str]] = {}
    for blocker in blockers:
        for tool in BLOCKER_TOOLS.get(blocker, []):
            wanted.setdefault(tool, []).append(blocker)
    primary = str((project.get("build_system") or {}).get("primary") or "")
    if "missing_build_tool" in blockers and primary in BUILD_TOOL_IDS:
        wanted.setdefault(BUILD_TOOL_IDS[primary], []).append("missing_build_tool")
    if args.with_optional:
        for tool, spec in tools_spec.items():
            if spec.get("optional"):
                wanted.setdefault(tool, []).append("optional")

    actions: List[Dict[str, Any]] = []
    for tool, reasons in wanted.items():
        spec = tools_spec.get(tool)
        if not spec:
            actions.append({"tool": tool, "blockers": reasons, "status": "skipped", "reason": "tool-sources.json 未定义该工具"})
            continue
        if args.only and tool not in args.only:
            actions.append({"tool": tool, "blockers": reasons, "status": "skipped", "reason": "不在 --only 范围内"})
            continue
        actions.append({"tool": tool, "blockers": reasons, "kind": spec.get("kind")})

    manual = [b for b in blockers if b in MANUAL_BLOCKERS]
    return actions, manual, {"plan_source": "blockers", "routes": [], "uncovered_blockers": []}


def write_report(path: Path, doc: Dict[str, Any]) -> None:
    """将安装报告以原子方式落盘到指定路径。"""
    atomic_write_json(path, doc, tmp_name=f"{path.name}.tmp-{os.getpid()}")


def _parse_args() -> argparse.Namespace:
    """解析并规范化工具自动安装器的命令行参数。"""
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--work-dir", required=True, type=Path, help="迁移任务工作目录")
    ap.add_argument("--preflight", type=Path, help="preflight.json 路径（默认 <work-dir>/reports/preflight.json）")
    ap.add_argument("--project-root", type=Path, help="工作副本路径，用于读取 .bazelversion 之类的版本声明")
    ap.add_argument("--sources", type=Path, default=SOURCES_DEFAULT, help=f"工具下载源清单（默认 {SOURCES_DEFAULT}）")
    ap.add_argument("--manifest", type=Path, default=MANIFEST_DEFAULT, help=f"机器级登记表（默认 {MANIFEST_DEFAULT}）")
    ap.add_argument("--tools-root", type=Path, help="工具安装根目录（默认取 tool-sources.json 的 tools_root_default）")
    ap.add_argument("--cache-root", type=Path, help="共享 Go 模块缓存目录（默认取 tool-sources.json 的 go_module_env.cache_root_default）")
    ap.add_argument("--only", help="只处理这些工具 id，逗号分隔")
    ap.add_argument("--routes", help="只按这些路线规划，逗号分隔（默认读 preflight.json 的 routing.involved_routes）")
    ap.add_argument("--with-optional", action="store_true", help="同时安装标记 optional 的工具（如 benchstat）")
    ap.add_argument("--dry-run", action="store_true", help="只输出计划，不下载、不安装、不登记")
    ap.add_argument("--offline", action="store_true", help="不联网，只使用 --offline-dir 中的预下载资产")
    ap.add_argument("--offline-dir", type=Path, help="预下载资产目录（默认 <work-dir>/downloads）")
    ap.add_argument("--no-sudo", action="store_true", help="不使用 sudo；系统包与 /usr/local 链接改由用户手动完成")
    ap.add_argument("--retries", type=int, default=2, help="单个下载的重试次数（默认 2）")
    ap.add_argument("--timeout", type=int, default=900, help="单步命令超时秒数（默认 900）")
    args = ap.parse_args()
    args.work_dir = args.work_dir.resolve()
    args.preflight = args.preflight or (args.work_dir / "reports" / "preflight.json")
    args.offline_dir = args.offline_dir or (args.work_dir / "downloads")
    if args.only:
        args.only = {t.strip() for t in args.only.split(",") if t.strip()}
    if args.routes:
        args.routes = [t.strip() for t in args.routes.split(",") if t.strip()]
    return args


def main() -> int:
    """命令行入口：规划并执行阶段 1 缺失工具安装，写出报告并输出汇总 JSON。"""
    args = _parse_args()
    try:
        sources = json.loads(args.sources.read_text(encoding="utf-8"))
        preflight = json.loads(args.preflight.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        sys.stderr.write(f"tool_installer: ERROR: cannot read input: {exc}\n")
        return 2
    args.tools_root = args.tools_root or Path(str(sources.get("tools_root_default") or "/opt/kunpeng-migration/tools"))

    matrix = load_route_tools()
    actions, manual, meta = plan_actions(preflight, sources, args, matrix)
    installer = Installer(args, sources, preflight)
    results: List[Dict[str, Any]] = []
    for action in actions:
        entry = dict(action)
        if entry.get("status") == "skipped":
            results.append(entry)
            continue
        if args.dry_run:
            entry["status"] = "planned"
            results.append(entry)
            continue
        spec = (sources.get("tools") or {}).get(action["tool"], {})
        entry.update(installer.execute(action["tool"], spec))
        results.append(entry)

    shared_gomodcache = installer.ensure_shared_gomodcache()

    summary = {"planned": 0, "installed": 0, "already_ready": 0, "failed": 0, "skipped": 0, "manual": len(manual)}
    for entry in results:
        status = str(entry.get("status") or "")
        if status in summary:
            summary[status] += 1
    report = {
        "schema_version": 1,
        "generated_at": now_iso(),
        "work_dir": str(args.work_dir),
        "preflight": str(args.preflight),
        "tools_root": str(args.tools_root),
        "manifest": str(args.manifest),
        "mode": "dry-run" if args.dry_run else ("offline" if args.offline else "online"),
        "plan_source": meta["plan_source"],
        "routes": meta["routes"],
        "uncovered_blockers": meta["uncovered_blockers"],
        "summary": summary,
        "actions": results,
        "manual_blockers": manual,
        "shared_gomodcache": shared_gomodcache,
    }
    if not args.dry_run:
        write_report(args.work_dir / "reports" / REPORT_NAME, report)

    sys.stdout.write(json.dumps({
        "execution_status": "failed" if summary["failed"] else "completed",
        "report": str(args.work_dir / "reports" / REPORT_NAME) if not args.dry_run else None,
        **summary,
    }, ensure_ascii=False) + "\n")
    return 1 if summary["failed"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
