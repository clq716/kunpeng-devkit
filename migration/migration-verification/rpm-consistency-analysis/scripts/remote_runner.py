#!/usr/bin/env python3
"""Runs ON the verification target (a local QEMU VM or a remote server
with the target OS). Verifies a single package target.

Usage: python3 remote_runner.py <base64-encoded-json>

The JSON target definition has the shape:
  {
    "name": "atop",
    "category": "系统监控工具",
    "description": "...",
    "mirror_base": "https://.../Packages/",
    "rpms": ["atop-2.7.1-4.mt.aarch64.rpm"],
    "pkg_names": ["atop"],
    "tests": [{"name": "版本信息", "cmd": "atop -V", "timeout": 15}]
  }

Two RPM source modes:
  * repo (default): each "rpms" entry is a file name relative to
    "mirror_base"; the runner curls it down from the source repository.
  * local_files: the orchestrator uploads the RPMs to a staging dir on the
    target and passes their absolute paths in "local_files". The runner
    skips the curl download and uses those paths directly (for verifying
    RPMs held in a local directory, e.g. locally built or copied packages).

It downloads/uploads the RPM(s), installs with dnf, runs each test case, and
prints the result as JSON between sentinel markers so the local orchestrator
can parse it reliably even if the SSH password prompt leaks. Successfully
installed packages are KEPT on the target (not removed), so downstream
packages with exact-version dependencies (e.g. yelp-devel requiring
yelp = 2:3.34.0-1.oe1) can resolve them directly.

Only the final JSON (wrapped in markers) is written to stdout. All subprocess
output is captured into the JSON, not inherited.
"""

import base64
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import traceback

BEGIN = "__OE_RESULT_JSON_BEGIN__"
END = "__OE_RESULT_JSON_END__"

INSTALL_TIMEOUT = 600   # seconds for dnf install
OUT_LIMIT = 3000        # max chars of captured output kept per step

# 核心系统类库依赖 -> 目标 OS 仓库可安装的替代包
# 当源版本 RPM 依赖核心类库低版本时, 先从目标 OS 默认源安装高版本替代,
# 再安装待测 RPM (高版本通常向下兼容低版本符号, 如 GLIBCXX_3.4.29)。
# 格式: (依赖模式子串, [目标 OS 仓库中的安装包名])
CORE_DEP_INSTALL_MAP = [
    ("python(abi) = 3.9", ["python3", "python3-libs"]),
    ("libpython3.9", ["python3-libs"]),
    ("python3.9dist", ["python3-setuptools", "python3-pip"]),
    ("libperl.so.5.34", ["perl-libs"]),
    ("MODULE_COMPAT_5.34", ["perl-libs"]),
    ("gcc-toolset-12", ["gcc", "gcc-c++", "cpp"]),
    ("libisl.so.15", ["isl"]),
    ("libcrypto.so.1.0.0", ["openssl-libs"]),
    ("libssl.so.1.0.0", ["openssl-libs"]),
    ("libcrypto.so.1.1", ["openssl-libs"]),
    ("libssl.so.1.1", ["openssl-libs"]),
    ("libLLVM-12", ["llvm-libs"]),
    ("libLLVM-15", ["llvm-libs"]),
    ("libsystemd-shared-249", ["systemd-libs"]),
    ("systemd = 249", ["systemd"]),
    ("systemd(aarch-64) = 249", ["systemd"]),
    ("systemd-libs = 249", ["systemd-libs"]),
    ("systemd-pam = 249", ["systemd"]),
    ("kernel-tools = 5.10", ["kernel-tools"]),
    ("GLIBCXX_3.4.29", ["libstdc++"]),
    ("GLIBCXX_3.4", ["libstdc++"]),
    ("CXXABI_1.3", ["libstdc++"]),
    ("libstdc++.so.6", ["libstdc++"]),
    ("libgcc_s.so.1", ["libgcc"]),
]


def _detect_core_dep_pkgs(requires_list):
    """从 RPM requires 列表检测核心系统类库依赖, 返回需预装的包名列表。

    若编排器未提供 compat_deps, 在 VM 上自动检测: 从 RPM 的 requires 中
    匹配 CORE_DEP_INSTALL_MAP, 返回去重后的目标 OS 可安装包名列表。
    """
    pkgs = []
    seen = set()
    for req in requires_list or []:
        req_low = req.lower()
        for pattern, install_pkgs in CORE_DEP_INSTALL_MAP:
            if pattern.lower() in req_low:
                for pkg in install_pkgs:
                    if pkg not in seen:
                        seen.add(pkg)
                        pkgs.append(pkg)
                break
    return pkgs


def _trunc(text, limit=OUT_LIMIT):
    if text is None:
        return ""
    text = text if isinstance(text, str) else text.decode("utf-8", "replace")
    if len(text) <= limit:
        return text
    head = limit // 2
    return text[:head] + "\n...[truncated %d chars]...\n" % (len(text) - limit) + text[-head:]


def _run(cmd, timeout, cwd=None):
    """Run a shell command, return dict with exit/stdout/stderr/duration."""
    t0 = time.monotonic()
    try:
        # 非交互 shell 不加载 /etc/profile, 先 source 以获得代理等环境变量
        wrapped = "[ -f /etc/profile ] && . /etc/profile >/dev/null 2>&1; " + cmd
        p = subprocess.run(
            ["sh", "-c", wrapped],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return {
            "exit": p.returncode,
            "stdout": _trunc(p.stdout),
            "stderr": _trunc(p.stderr),
            "duration": round(time.monotonic() - t0, 2),
            "timed_out": False,
        }
    except subprocess.TimeoutExpired as e:
        out = e.stdout or ""
        err = e.stderr or ""
        if isinstance(out, bytes):
            out = out.decode("utf-8", "replace")
        if isinstance(err, bytes):
            err = err.decode("utf-8", "replace")
        return {
            "exit": 124,
            "stdout": _trunc(out),
            "stderr": _trunc(err),
            "duration": round(time.monotonic() - t0, 2),
            "timed_out": True,
        }
    except Exception as e:
        return {
            "exit": 1,
            "stdout": "",
            "stderr": _trunc(str(e)),
            "duration": round(time.monotonic() - t0, 2),
            "timed_out": False,
        }


def _rpm_info(rpm_path):
    """Extract metadata from an RPM file via rpm -qpi."""
    fields = {}
    # NOTE: build the --qf string by concatenation, NOT with the % operator,
    # because the rpm query format uses %{NAME} which conflicts with Python's
    # %-formatting (would raise "unsupported format character '{'").
    qf = (
        "Name: %{NAME}\\n"
        "Version: %{VERSION}\\n"
        "Release: %{RELEASE}\\n"
        "Arch: %{ARCH}\\n"
        "Summary: %{SUMMARY}\\n"
        "Vendor: %{VENDOR}\\n"
        "License: %{LICENSE}\\n"
        "URL: %{URL}\\n"
        "Size: %{SIZE}\\n"
        "BuildTime: %{BUILDTIME}\\n"
        "Description: %{DESCRIPTION}\\n"
    )
    raw = _run("rpm -qpi --qf '" + qf + "' " + rpm_path, 30)
    txt = raw["stdout"]
    for line in txt.splitlines():
        m = re.match(r"^([A-Za-z]+):\s?(.*)$", line)
        if m:
            fields[m.group(1).lower()] = m.group(2).strip()
    # requires (dedupe: rpm -qpR lists /bin/sh once per scriptlet hook)
    req = _run("rpm -qpR --requires %s 2>/dev/null | grep -vE '^(rpmlib|config|rtld|libc\\.so|ld-linux|/ld-linux)' | awk '!seen[$0]++' | head -40" % rpm_path, 30)
    fields["requires"] = [ln.strip() for ln in req["stdout"].splitlines() if ln.strip()]
    fields["size_human"] = _run("ls -lh %s | awk '{print $5}'" % rpm_path, 10)["stdout"].strip()
    return fields


DISK_HEADROOM = 200 * 1024 * 1024  # 预留空间: dnf 元数据 + 依赖下载 (字节)


def _estimate_disk_local(work, local_files):
    """估算安装本地 RPM 所需空间 vs 临时目录可用空间。

    local_files 模式下 RPM 已上传到验证目标, 直接按文件实际大小求和
    (无需 curl HEAD)。返回 (need_bytes, avail_bytes)。
    """
    df = _run("df -Pk %s | awk 'NR==2 {print $4}'" % work, 15)
    try:
        avail = int(df["stdout"].strip()) * 1024
    except (ValueError, AttributeError):
        return None, None
    need = DISK_HEADROOM
    for path in local_files:
        st = _run("stat -c %s %s" % ("%s", path), 10)
        try:
            need += int(st["stdout"].strip())
        except (ValueError, AttributeError):
            return None, None
    return need, avail


def _estimate_disk(work, mirror_base, rpms):
    """估算下载所需空间 vs 临时目录可用空间, 返回 (need_bytes, avail_bytes)。

    需要空间 = 各 RPM 的 Content-Length 之和 + DISK_HEADROOM 预留。
    任一为 None 表示无法估算 (df 或 HEAD 拿不到), 由调用方决定 (跳过预检,
    不误判 disk_full, 依赖 dnf 自然失败兜底)。
    """
    df = _run("df -Pk %s | awk 'NR==2 {print $4}'" % work, 15)
    try:
        avail = int(df["stdout"].strip()) * 1024
    except (ValueError, AttributeError):
        return None, None
    need = DISK_HEADROOM
    for rpm in rpms:
        url = mirror_base + rpm
        cl = _run(
            "curl -sIL --connect-timeout 10 %s | grep -i '^Content-Length:' | "
            "tail -1 | awk '{print $2}'" % url, 20)
        try:
            length = int(cl["stdout"].strip())
        except (ValueError, AttributeError):
            return None, None  # HEAD 拿不到长度, 跳过预检
        need += length
    return need, avail


def verify_target(target):
    name = target["name"]
    mirror_base = target["mirror_base"].rstrip("/") + "/"
    rpms = target["rpms"]
    pkg_names = target.get("pkg_names") or [name]
    tests = target.get("tests", [])
    compat_deps = target.get("compat_deps", [])  # 兼容依赖: 编排器传入或自动检测
    work = tempfile.mkdtemp(prefix="oe_verify_%s_" % name)
    result = {
        "name": name,
        "category": target.get("category", ""),
        "description": target.get("description", ""),
        "rpms": [],
        "install": None,
        "tests": [],
        "cleanup": None,
        "skipped_tests": False,
        "overall": "unknown",
    }

    # 1. 磁盘空间预检: 下载所需空间 vs 临时目录可用空间
    # 空间不足直接标记 disk_full 返回 (避免下载/安装中途失败, 也便于报告区分)。
    # 无法估算 (df/HEAD 拿不到) 时跳过预检, 依赖 dnf 自然失败兜底, 不误判。
    # local_files 模式下 RPM 已在目标上, 按本地文件实际大小估算。
    if target.get("local_files"):
        need, avail = _estimate_disk_local(work, target["local_files"])
    else:
        need, avail = _estimate_disk(work, mirror_base, rpms)
    result["disk_check"] = {
        "need_bytes": need,
        "avail_bytes": avail,
        "sufficient": (need is None or avail is None or need <= avail),
    }
    if need is not None and avail is not None and need > avail:
        result["install"] = {
            "exit": 1, "stdout": "", "duration": 0, "timed_out": False,
            "stderr": "disk space insufficient: need %d bytes, avail %d bytes" % (need, avail),
        }
        result["overall"] = "disk_full"
        result["skipped_tests"] = True
        _cleanup_work(work)
        return result

    # 1.5 Obtain RPM files and gather metadata.
    # local_files 模式: 编排器已把 RPM 上传到目标机, 直接用其路径 (跳过 curl 下载);
    # repo 模式 (默认): 从 mirror_base curl 下载到临时目录。
    local_files = []
    if target.get("local_files"):
        local_files = [os.path.join(work, os.path.basename(p)) for p in target["local_files"]]
        for src, dest in zip(target["local_files"], local_files):
            # 用硬链接/复制把已上传的 RPM 归集到临时目录 (避免源被后续清理)
            shutil.copy2(src, dest)
            meta = _rpm_info(dest)
            result["rpms"].append({
                "file": os.path.basename(dest),
                "local_path": dest,
                "download": {"exit": 0, "stdout": "local file (uploaded by orchestrator)", "stderr": "", "duration": 0, "timed_out": False},
                "meta": meta,
            })
    else:
        for rpm in rpms:
            url = mirror_base + rpm
            dest = os.path.join(work, rpm)
            dl = _run("curl -fsSL --connect-timeout 15 -o %s %s && ls -l %s" % (dest, url, dest), 60)
            meta = None
            if dl["exit"] == 0 and os.path.exists(dest):
                meta = _rpm_info(dest)
                local_files.append(dest)
            result["rpms"].append({
                "file": rpm,
                "url": url,
                "download": dl,
                "meta": meta,
            })

    if not local_files:
        result["install"] = {"exit": 1, "stdout": "", "stderr": "download failed", "duration": 0, "timed_out": False}
        result["overall"] = "download_failed"
        _cleanup_work(work)
        return result

    # 2. RPM 完整性校验: 下载后校验包内文件 digest (不校验签名, 源仓库无签名要求)
    # 损坏的 RPM (截断/篡改) 会在 rpm -K 报 digest 错误。单独标记 corrupt,
    # 与 install_failed (依赖不满足/真实不兼容) 区分开。
    corrupt = []
    for rpm in rpms:
        dest = os.path.join(work, rpm)
        k = _run("rpm -K --nosignature %s 2>&1" % dest, 30)
        if k["exit"] != 0 or "digests OK" not in k["stdout"]:
            corrupt.append({"file": rpm, "rpm_k": k["stdout"].strip()})
    if corrupt:
        result["install"] = {
            "exit": 1, "stdout": "", "duration": 0, "timed_out": False,
            "stderr": "rpm integrity check failed: %s" % json.dumps(corrupt, ensure_ascii=False),
        }
        result["overall"] = "corrupt"
        result["skipped_tests"] = True
        _cleanup_work(work)
        return result

    # 2. Pre-check: are any already installed?
    pre = _run("rpm -q " + " ".join(pkg_names) + " >/dev/null 2>&1; echo $?", 30)
    result["precheck_installed"] = pre["stdout"].strip() == "0"

    # 2.5 Detect & install core system library deps from target OS repositories
# 若编排器未提供 compat_deps, 从 RPM requires 自动检测核心系统类库依赖,
# 映射到目标 OS 仓库可安装的包名, 在安装 RPM 前先预装。
    # 逐个安装 (鲁棒: 某些包目标 OS 仓库可能不存在, 不影响其它包)。
    compat_installed_pkgs = []
    if not compat_deps:
        all_requires = []
        for rpm_entry in result["rpms"]:
            meta = rpm_entry.get("meta") or {}
            all_requires.extend(meta.get("requires") or [])
        compat_deps = _detect_core_dep_pkgs(all_requires)
    if compat_deps:
        result["compat_deps"] = compat_deps
        dep_pkgs = []
        for dep in compat_deps:
            if isinstance(dep, dict):
                pkgs_list = dep.get("install_pkgs") or []
                if not pkgs_list and dep.get("install_pkg"):
                    pkgs_list = [dep["install_pkg"]]
            else:
                pkgs_list = [dep]
            for pkg in pkgs_list:
                if pkg and pkg not in dep_pkgs:
                    dep_pkgs.append(pkg)
        if dep_pkgs:
            install_results = []
            for pkg in dep_pkgs:
                r = _run("dnf install -y %s" % pkg, INSTALL_TIMEOUT)
                install_results.append({
                    "pkg": pkg,
                    "exit": r["exit"],
                    "duration": r["duration"],
                    "stdout": _trunc(r["stdout"], 800),
                    "stderr": _trunc(r["stderr"], 400),
                })
            result["compat_install"] = {
                "packages": dep_pkgs,
                "results": install_results,
            }
            compat_installed_pkgs = dep_pkgs

    # 3. Install with dnf (resolves deps from the target OS repositories)
    # local_files 模式: local_files 已指向临时目录中的副本, 直接安装。
    install_cmd = "dnf install -y " + " ".join(local_files)
    inst = _run(install_cmd, INSTALL_TIMEOUT)
    # Determine effective install success: query the EXACT NEVRA of each
    # downloaded RPM (name-version-release.arch). Merely `rpm -q <pkg_name>`
    # would match a native target-OS package of the same name but different
    # version (e.g. 22.03's glib2-2.68.1), falsely reporting a 20.03 RPM as
    # installed even when dnf failed (nothing provides libffi.so.7).
    nevra_targets = []
    for rpm_entry in result["rpms"]:
        meta = rpm_entry.get("meta") or {}
        if meta.get("name") and meta.get("version") and meta.get("release"):
            nevra = "%s-%s-%s.%s" % (
                meta["name"], meta["version"], meta["release"],
                meta.get("arch", ""))
            nevra_targets.append(nevra)
    if nevra_targets:
        q = _run("rpm -q " + " ".join(nevra_targets) + " 2>&1", 30)
        # rpm -q <exact nevra> exits 0 only when THAT exact build is installed
        installed_now = q["exit"] == 0
    else:
        q = _run("rpm -q " + " ".join(pkg_names) + " 2>&1", 30)
        installed_now = q["exit"] == 0
    inst["installed"] = installed_now
    inst["query"] = q["stdout"].strip()
    inst["used_nodeps"] = False

    # 注意: 不使用 rpm -ivh --nodeps 回退。依赖缺失的包即使 --nodeps 强装成功,
    # 实际运行时也会因缺失的共享库/符号而功能不可用 (如 libIlmImf-2_2.so.22、
    # libreadline.so.7、libnetsnmp.so.35 等 22.03 不存在的 ABI)。一致性分析要求
    # 一律用 dnf 安装, 只有 dnf 能解析全部依赖才算兼容, 保证安装的包功能可用。
    result["install"] = inst

    if not installed_now:
        result["overall"] = "install_failed"
        result["skipped_tests"] = True
        _cleanup_work(work)
        return result

    # 4. Run tests
    passed = 0
    failed = 0
    for t in tests:
        tname = t.get("name", "")
        tcmd = t.get("cmd", "")
        ttimeout = t.get("timeout", 30)
        tr = _run(tcmd, ttimeout)
        ok = tr["exit"] == 0 and not tr.get("timed_out", False)
        if ok:
            passed += 1
        else:
            failed += 1
        result["tests"].append({
            "name": tname,
            "cmd": tcmd,
            "timeout": ttimeout,
            "result": "pass" if ok else "fail",
            "exit": tr["exit"],
            "duration": tr["duration"],
            "stdout": tr["stdout"],
            "stderr": tr["stderr"],
            "timed_out": tr.get("timed_out", False),
        })
    result["tests_passed"] = passed
    result["tests_failed"] = failed
    result["tests_total"] = len(tests)
    if failed == 0 and passed > 0:
        result["overall"] = "pass"
    elif passed == 0 and failed > 0:
        result["overall"] = "test_failed"
    elif passed > 0 and failed > 0:
        result["overall"] = "partial"
    else:
        result["overall"] = "no_tests"

    # 5. 清理: 只删除临时目录, 不卸载已安装的包。
    # 成功安装的 RPM 保留在目标系统上 (不执行 dnf remove), 以便被下游包
    # 精确版本依赖 (如 yelp-devel 依赖 yelp = 2:3.34.0-1.oe1) 时可直接满足。
    # 卸载会移除已验证的源版本包, 导致后续依赖它的包报 "nothing provides"。
    result["cleanup"] = {
        "kept": True,
        "note": "成功安装的包保留在目标系统上, 不执行卸载清理",
    }
    _cleanup_work(work)
    return result


def _cleanup_work(work):
    try:
        shutil.rmtree(work, ignore_errors=True)
    except Exception:
        pass


def main():
    if len(sys.argv) < 2:
        print("Usage: remote_runner.py <base64-json>", file=sys.stderr)
        return 2
    try:
        raw = base64.b64decode(sys.argv[1])
        target = json.loads(raw)
    except Exception as e:
        print("Failed to decode target: %s" % e, file=sys.stderr)
        return 2
    try:
        result = verify_target(target)
    except Exception:
        result = {
            "name": target.get("name", "?"),
            "overall": "error",
            "error": traceback.format_exc(),
        }
    print(BEGIN)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    print(END)
    return 0


if __name__ == "__main__":
    sys.exit(main())
