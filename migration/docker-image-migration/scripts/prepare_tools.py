#!/usr/bin/env python3
"""Prepare the container-migration ai-migration tool package.

Download URLs are assembled from AI_MIGRATION_TOOL_VERSION + AI_MIGRATION_TOOL_DOWNLOAD_BASE
(see references/config_reference.md §9); the scene manifest only declares the per-arch file names.
"""

import argparse
import json
import os
from pathlib import Path, PurePosixPath
import platform
import re
import shlex
import shutil
import struct
import subprocess
import sys
import tarfile
import tempfile
from urllib.parse import unquote, urlsplit
from urllib.request import urlopen


SCENE_ROOT = "/opt/kunpeng-migration/docker_image_migration"
TOOLS_ROOT = "/opt/kunpeng-migration/tools"
MANIFEST = Path(__file__).resolve().parents[1] / "assets" / "migration-plan-tool.json"
ARCH_ALIASES = {"arm64": "aarch64", "amd64": "x86_64"}
ELF_MACHINE = {"aarch64": 183, "x86_64": 62}
DEFAULT_TOOL_VERSION = "26.2.T5"  # 默认 AI_MIGRATION_TOOL_VERSION，与 references/config_reference.md §9 保持一致
DEFAULT_DOWNLOAD_BASE = "https://kunpeng-repo.obs.cn-north-4.myhuaweicloud.com/Kunpeng%20DevKit"  # 默认 AI_MIGRATION_TOOL_DOWNLOAD_BASE
ARCH_PACKAGE_NAME = {"aarch64": "Kunpeng", "x86_64": "x86-64"}  # 下载 URL 与文件名中的架构后缀


def assembled_file_name(version, arch):
    """按版本与架构拼装原始包文件名（与 config_reference.md §9 的公式一致）。"""
    return "DevKit-AI-Migration-Tool-{}-Linux-{}.tar.gz".format(version, ARCH_PACKAGE_NAME[arch])


def assemble_download_url(base, version, arch):
    """按 基址 + 版本 + 架构 拼装下载 URL（Kunpeng DevKit 官方 OBS 目录规则）。"""
    parsed = urlsplit(str(base))
    if parsed.scheme != "https" or not parsed.netloc:
        raise ValueError("AI_MIGRATION_TOOL_DOWNLOAD_BASE 必须是完整 HTTPS 地址: " + str(base))
    return "{}/Kunpeng%20DevKit%20{}/{}".format(str(base).rstrip("/"), version, assembled_file_name(version, arch))


def normalize_arch(value):
    return ARCH_ALIASES.get(value.lower(), value.lower())


def load_packages(manifest=MANIFEST, version=DEFAULT_TOOL_VERSION, base=DEFAULT_DOWNLOAD_BASE):
    """Read the declared file names per arch; download URLs are assembled from version + base."""
    with Path(manifest).open(encoding="utf-8") as stream:
        data = json.load(stream)
    packages = data.get("packages")
    if not isinstance(packages, list) or not packages:
        raise ValueError("工具声明缺少 packages")
    result = {}
    for package in packages:
        if not isinstance(package, dict):
            raise ValueError("packages 中的每项必须是对象")
        arch = package.get("arch")
        name = package.get("file_name")
        if arch not in ELF_MACHINE:
            raise ValueError("不支持的工具包架构: " + str(arch))
        if not isinstance(name, str) or not name.endswith(".tar.gz") or Path(name).name != name:
            raise ValueError("file_name 必须是安全的 tar.gz 文件名")
        url = assemble_download_url(base, version, arch)
        url_basename = unquote(urlsplit(url).path).rsplit("/", 1)[-1]
        if url_basename != name:
            raise ValueError("拼装 URL 实际指向 " + url_basename + "，与 file_name 声明的 "
                             + name + " 不一致；请同步更新声明文件，或调整 --tool-version 与声明一致")
        if arch in result:
            raise ValueError("同一架构只能声明一个工具包: " + arch)
        result[arch] = {"arch": arch, "file_name": name, "download_url": url}
    if set(result) != set(ELF_MACHINE):
        raise ValueError("工具声明必须同时包含 aarch64 和 x86_64")
    return result


def package_paths(root, package):
    packages_dir = Path(root) / "packages"
    archive = packages_dir / package["file_name"]
    package_dir = packages_dir / package["file_name"][:-7]
    return packages_dir, archive, package_dir, package_dir / "ai-migration"


def _validate_link_target(member):
    target = PurePosixPath(member.linkname)
    if target.is_absolute() or "\\" in member.linkname or ":" in member.linkname:
        raise ValueError("压缩包链接指向外部: " + member.name)
    parts = list(PurePosixPath(member.name).parent.parts) if member.issym() else []
    for part in target.parts:
        if part == "..":
            if not parts:
                raise ValueError("压缩包链接越界: " + member.name)
            parts.pop()
        elif part not in ("", "."):
            parts.append(part)


def validate_archive(archive):
    """Reject archive paths and links that could escape the package directory."""
    with tarfile.open(archive, "r:gz") as bundle:
        members = bundle.getmembers()
        if not members:
            raise ValueError("工具压缩包为空")
        links = set()
        for member in members:
            path = PurePosixPath(member.name)
            if path.is_absolute() or ".." in path.parts or "\\" in member.name or ":" in member.name:
                raise ValueError("压缩包包含越界路径: " + member.name)
            if not (member.isfile() or member.isdir() or member.issym() or member.islnk()):
                raise ValueError("压缩包包含不支持的特殊文件: " + member.name)
            if member.issym() or member.islnk():
                links.add("/".join(path.parts))
                _validate_link_target(member)
        for member in members:
            if any("/".join(parent.parts) in links for parent in PurePosixPath(member.name).parents):
                raise ValueError("压缩包成员不能穿过链接目录: " + member.name)
    return True


def verify_entry(entry, package_dir, arch):
    if package_dir.is_symlink() or entry.is_symlink() or not entry.is_file():
        return False
    try:
        entry.resolve().relative_to(package_dir.resolve())
    except (ValueError, OSError, RuntimeError):
        return False
    with entry.open("rb") as stream:
        header = stream.read(20)
    if len(header) < 20 or header[:4] != b"\x7fELF" or header[4] != 2 or header[5] not in (1, 2):
        return False
    machine = struct.unpack("<H" if header[5] == 1 else ">H", header[18:20])[0]
    if machine != ELF_MACHINE[arch]:
        return False
    return True


def lookup_tools_archive(package, tools_root=None):
    """Return the user-uploaded archive in the global TOOLS dir, or None."""
    tools_dir = Path(TOOLS_ROOT if tools_root is None else tools_root)
    candidate = tools_dir / package["file_name"]
    if not tools_dir.is_dir():
        print("[tools-lookup] 全局 TOOLS 目录不存在，跳过: " + str(tools_dir), file=sys.stderr)
        return None
    if not candidate.is_file() or candidate.is_symlink():
        print("[tools-lookup] TOOLS 目录中未找到声明的工具包，继续场景包仓查找: " + str(candidate), file=sys.stderr)
        return None
    try:
        validate_archive(candidate)
    except (OSError, ValueError, tarfile.TarError) as error:
        print("[tools-lookup] WARN: TOOLS 中的工具包校验失败，视为未命中: " + str(candidate)
              + "（" + str(error) + "）", file=sys.stderr)
        return None
    print("[tools-lookup] TOOLS 命中，优先使用全局工具包: " + str(candidate), file=sys.stderr)
    return candidate


def ensure_archive(root, package, tools_root=None):
    packages_dir, archive, _, _ = package_paths(root, package)
    packages_dir.mkdir(parents=True, exist_ok=True)
    tools_archive = lookup_tools_archive(package, tools_root)
    if tools_archive is not None:
        return tools_archive
    upload_hint = "请将完整原始包上传到全局 TOOLS 目录: " + str(Path(TOOLS_ROOT if tools_root is None else tools_root) / package["file_name"])
    if archive.is_file() and not archive.is_symlink():
        try:
            validate_archive(archive)
            return archive
        except (OSError, ValueError, tarfile.TarError):
            pass

    fd, temp_name = tempfile.mkstemp(prefix=".download-", suffix=".part", dir=packages_dir)
    os.close(fd)
    partial = Path(temp_name)
    try:
        with urlopen(package["download_url"], timeout=60) as response, partial.open("wb") as output:
            shutil.copyfileobj(response, output)
        validate_archive(partial)
        os.replace(partial, archive)
    except Exception as error:
        raise ValueError("工具包下载或校验失败: " + str(error) + "；" + upload_hint) from error
    finally:
        if partial.exists():
            partial.unlink()
    return archive


def extract_package(root, package, archive):
    packages_dir, _, package_dir, entry = package_paths(root, package)
    if verify_entry(entry, package_dir, package["arch"]):
        return package_dir
    with tempfile.TemporaryDirectory(prefix=".extract-", dir=packages_dir) as temp_name:
        temp_dir = Path(temp_name)
        with tarfile.open(archive, "r:gz") as bundle:
            validate_archive(archive)
            bundle.extractall(temp_dir)
        extracted_dir = temp_dir / package_dir.name
        extracted_entry = extracted_dir / "ai-migration"
        if not verify_entry(extracted_entry, extracted_dir, package["arch"]):
            raise ValueError("压缩包内缺少正确架构的 ai-migration 入口: " + str(entry))
        if package_dir.is_symlink() or package_dir.is_file():
            package_dir.unlink()
        elif package_dir.exists():
            shutil.rmtree(package_dir)
        shutil.move(str(extracted_dir), str(package_dir))
    if not verify_entry(entry, package_dir, package["arch"]):
        raise ValueError("工具包解压后入口不可用: " + str(entry))
    return package_dir


def prepare_local(root, package, tools_root=None):
    # TOOLS 检查必须先于解压成果复用，否则稳态下全局工具包永远不会被使用。
    _, archive, package_dir, entry = package_paths(root, package)
    if verify_entry(entry, package_dir, package["arch"]):
        if lookup_tools_archive(package, tools_root) is not None:
            print("[tools-lookup] TOOLS 命中，包仓解压成果可用，直接复用: " + str(package_dir), file=sys.stderr)
        return package_dir
    archive = ensure_archive(root, package, tools_root)
    try:
        return extract_package(root, package, archive)
    except (OSError, ValueError, tarfile.TarError) as error:
        raise ValueError(str(error) + "；请检查或重新上传原始包: " + str(archive)) from error


def deploy_x86(root, package, archive, host):
    if not re.fullmatch(r"(?:[A-Za-z0-9_.-]+@)?[A-Za-z0-9][A-Za-z0-9.-]*", host):
        raise ValueError("--x86-host 必须是 host、SSH 别名或 user@host")
    remote_root = PurePosixPath(str(root).replace("\\", "/"))
    packages_dir = remote_root / "packages"
    remote_archive = packages_dir / package["file_name"]
    package_dir = packages_dir / package["file_name"][:-7]
    entry = package_dir / "ai-migration"
    q = shlex.quote
    # accept-new：首次连接新主机自动接受指纹（等价人工确认一次），已知主机指纹变化仍拒绝；
    # BatchMode 禁止交互式密码输入，要求免密钥登录。
    ssh = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
           "-o", "StrictHostKeyChecking=accept-new", host]
    try:
        probe = subprocess.run(ssh + ['test "$(uname -m)" = x86_64'], check=False, timeout=30,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        raise ValueError("连接 " + host + " 超时；请检查网络连通性与远端 SSH 服务状态")
    except OSError as error:
        raise ValueError("无法启动 ssh 命令: " + str(error))
    if probe.returncode != 0:
        if probe.returncode == 1:
            raise ValueError("已连接 " + host + "，但该机器不是 x86_64（uname -m 不匹配）；请确认采集机地址")
        raise ValueError("无法连接或认证失败: " + host + "（ssh 退出码 " + str(probe.returncode) + "）；"
                         "请确认：① 网络可达且远端 SSH 服务已启动；② 已配置免密钥登录"
                         "（BatchMode 模式不支持交互式密码）；③ 目标机指纹未被更换。"
                         "可先手动执行 ssh " + host + " uname -m 验证")
    arch_check = "test -f " + q(str(entry)) + " && [ \"$(od -An -tu2 -j18 -N2 " + q(str(entry)) + " | tr -d ' ')\" = 62 ]"
    ready = subprocess.run(ssh + [arch_check],
                           check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
    if ready.returncode == 0:
        return {"host": host, "tool_dir": str(package_dir), "reused": True}

    try:
        subprocess.run(ssh + ["mkdir -p " + q(str(packages_dir))], check=True, timeout=30,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as error:
        raise ValueError("在 " + host + " 上创建包目录失败: " + str(packages_dir) + "；" + str(error)) from error
    scp_command = ["scp", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
                   "-o", "StrictHostKeyChecking=accept-new",
                   str(archive), host + ":" + str(remote_archive)]
    scp_error = None
    for _attempt in (1, 2):  # 传输抖动重试一次，两次都失败才报错
        try:
            subprocess.run(scp_command, check=True, timeout=600)
            scp_error = None
            break
        except (OSError, subprocess.SubprocessError) as error:
            scp_error = error
    if scp_error is not None:
        raise ValueError("x86 工具包 SCP 传输失败（已重试 1 次）；ARM 原始包路径: " + str(archive)
                         + "；x86 上传目标路径: " + str(remote_archive) + "；" + str(scp_error)) from scp_error
    command = "set -eu; if [ -e " + q(str(package_dir)) + " ]; then rm -rf " + q(str(package_dir)) + "; fi; " \
              + "tar -xzf " + q(str(remote_archive)) + " -C " + q(str(packages_dir)) + "; " \
              + "test -f " + q(str(entry)) + " && [ \"$(od -An -tu2 -j18 -N2 " + q(str(entry)) + " | tr -d ' ')\" = 62 ]"
    try:
        subprocess.run(ssh + [command], check=True, timeout=240)
    except (OSError, subprocess.SubprocessError) as error:
        raise ValueError("x86 工具包远端准备失败；ARM 主控原包路径: " + str(archive)
                         + "；x86 原包上传路径: " + str(remote_archive) + "；" + str(error)) from error
    return {"host": host, "archive": str(remote_archive), "tool_dir": str(package_dir), "reused": False}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--x86-host", help="在 ARM 主控端将 x86 原始包通过 SCP 传到远端")
    parser.add_argument("--tool-version", default=DEFAULT_TOOL_VERSION,
                        help="ai-migration 工具包版本号（AI_MIGRATION_TOOL_VERSION）；下载 URL 按 基址/版本/架构 拼装")
    parser.add_argument("--download-base", default=DEFAULT_DOWNLOAD_BASE,
                        help="工具包下载基址（AI_MIGRATION_TOOL_DOWNLOAD_BASE），必须是完整 HTTPS 地址")
    args = parser.parse_args(argv)
    try:
        packages = load_packages(version=args.tool_version, base=args.download_base)
        host_arch = normalize_arch(platform.machine())
        if args.x86_host:
            if platform.system() != "Linux" or host_arch != "aarch64":
                raise ValueError("--x86-host 必须从 Linux ARM64 主控端执行")
            package = packages["x86_64"]
            archive = ensure_archive(SCENE_ROOT, package)
            result = {"scene_root": SCENE_ROOT,
                      "remote": deploy_x86(SCENE_ROOT, package, archive, args.x86_host)}
        else:
            arch = host_arch
            if arch not in packages:
                raise ValueError("当前机器架构不受支持: " + host_arch)
            package = packages[arch]
            tool_dir = prepare_local(SCENE_ROOT, package)
            result = {"scene_root": SCENE_ROOT, "arch": arch,
                      "archive": str(package_paths(SCENE_ROOT, package)[1]),
                      "tool_dir": str(tool_dir), "entry": str(tool_dir / "ai-migration")}
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except (OSError, ValueError, tarfile.TarError, subprocess.SubprocessError) as error:
        print("[ERROR] " + str(error), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
