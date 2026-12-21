"""独立构建锁版本的 Plan 9 CFG/CPG Go 提取器二进制，与目标迁移项目完全隔离。

离线模式使用随工具分发的 vendor/ 目录，由 --build-go 或本机 PATH 提供 Go >= 1.23。
"""

import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time

_SCRIPTS_DIR = Path(__file__).resolve().parents[1]
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

from analyzer_common import (  # noqa: E402
    ANALYSIS_ASSETS_DIR, ensure_import_paths, go_register_aliases, isolated_go_environment, load_json_dict, run_process_group,
)

ensure_import_paths()

MIN_GO_VERSION = "go1.23.0"
GO_VERSION = "go1.23"
# 首次构建宽裕超时；带 vendor/ 与宿主机 Go >= 1.23 时通常数秒内离线完成。
BUILD_TIMEOUT = 900
MODULE_FILES = ("go.mod", "go.sum", "main.go", "syntax.go", "hosts.go", "dispatch.go", "slice_dispatch.go", "preprocess.go",
                "macro_origin.go", "asmheader.go", "address_expr.go", "local_layout.go", "header_layout.go", "array_types.go", "value_layout.go", "readonly.go", "sdk_scalars.go")


class PreparationError(ValueError):
    """准备或编译 `plan9-cfg` 辅助二进制失败时抛出。"""


def overlaps(first, second):
    """判断两个路径是否相等或存在父子包含关系，用于防止输出与项目目录重叠。"""
    return first == second or first in second.parents or second in first.parents


def output_directory(parent, name):
    """确保 `parent/name` 为普通目录而非符号链接，不存在时自动创建。"""
    directory = parent / name
    if directory.is_symlink():
        raise PreparationError(f"Output directory must not be a symlink: {directory}")
    directory.mkdir(exist_ok=True)
    return directory


def build_environment(project, build_dir, temporary, goproxy="off", gosumdb="off"):
    """清除宿主 Go 构建设置，保留运行时资源限制，隔离 PATH、缓存与临时目录。"""
    cache = output_directory(build_dir, "cache")
    gopath = output_directory(cache, "gopath")
    module_cache = output_directory(cache, "modules")
    build_cache = output_directory(cache, "build")
    if goproxy == "off" and gosumdb != "off":
        raise PreparationError("Set an authorized GOPROXY before enabling an online checksum database")
    # 拒绝从待迁移源码树中解析 Go 启动器或版本封装脚本。
    path_entries = []
    for entry in os.environ.get("PATH", os.defpath).split(os.pathsep):
        directory = Path(entry)
        if directory.is_absolute() and not overlaps(directory.resolve(), project):
            path_entries.append(entry)
    sandbox_tmp = output_directory(temporary, "tmp")
    sandbox_config = output_directory(temporary, "config")
    # Go 的后台计数进程可能在 TemporaryDirectory 清理期间重建目录。
    # 只在本次构建的隔离配置中关闭计数，不触碰用户的配置。
    telemetry = output_directory(output_directory(sandbox_config, "go"), "telemetry")
    with (telemetry / "mode").open("x", encoding="ascii") as mode:
        mode.write("off\n")
    environment = isolated_go_environment()
    environment.update(
        PATH=os.pathsep.join(path_entries),
        TMPDIR=str(sandbox_tmp),
        XDG_CONFIG_HOME=str(sandbox_config),
        LC_ALL="C",
        CGO_ENABLED="0",
        GOENV="off",
        GOFLAGS="",
        GOWORK="off",
        GOTMPDIR=str(sandbox_tmp),
        GOTOOLCHAIN="local",
        GOPATH=str(gopath),
        GOMODCACHE=str(module_cache),
        GOCACHE=str(build_cache),
        GOPROXY=goproxy,
        GOSUMDB=gosumdb,
        GOVCS="*:off",
        GOAUTH="off",
    )
    return environment


def run_go(executable, args, cwd, environment, deadline):
    """在截止时间预算内以独立进程组运行 `go` 子命令；超时强杀整组并按宽限期回收管道。"""
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise PreparationError(f"CFG helper preparation exceeded {BUILD_TIMEOUT} seconds")
    rc, stdout, stderr, timed_out = run_process_group(
        [str(executable), *args],
        cwd=cwd,
        env=environment,
        timeout=remaining,
        merge_stderr=False,
    )
    if timed_out:
        raise PreparationError(
            f"CFG helper preparation exceeded {BUILD_TIMEOUT} seconds during go {args[0]}"
        )
    if rc != 0:
        details = (stderr.strip() or stdout.strip())[-1400:]
        reason = f"go {args[0]} failed (exit {rc})"
        raise PreparationError(f"{reason}: {details}" if details else reason)
    return stdout


def version_key(version_string):
    """提取版本串前 3 段数字用于比较（如 `go1.26.10` / `go1.27rc1`）；不足 3 段返回 `(0, 0, 0)`。"""
    digits = re.findall(r"\d+", version_string)
    return tuple(int(part) for part in digits[:3]) if len(digits) >= 3 else (0, 0, 0)


def resolve_launcher(build_go, work_dir, sanitized_path):
    """按显式 `--build-go` 或宿主机 PATH 解析 Go 构建启动器。"""
    launcher = os.fspath(build_go or "go")
    if not os.path.dirname(launcher):
        launcher = shutil.which(launcher, path=sanitized_path)
    if not launcher:
        raise PreparationError(f"Go launcher unavailable: {build_go or 'go'}; provide --build-go or ensure Go >= 1.23 is on PATH")
    try:
        resolved = Path(launcher).expanduser().resolve(strict=True)
    except OSError as exc:
        raise PreparationError(f"Cannot use Go launcher {launcher}: {exc}") from exc
    if not resolved.is_file() or not os.access(resolved, os.X_OK):
        raise PreparationError(f"Cannot use Go launcher {launcher}: not an executable file")
    return resolved, "explicit" if build_go else "PATH"


def _toolchain_headers(root, architecture):
    """只嵌入登记的 GOROOT 头。键与 cmd/asm 的 -I $GOROOT/pkg/include 相对查找一致。"""
    root = root.resolve(strict=True)
    paths = architecture.get("assembler_headers")
    if not isinstance(paths, dict) or not paths:
        raise PreparationError("Invalid assembler_headers")
    for name, required in paths.items():
        path = Path(name)
        if (type(required) is not bool or path.is_absolute() or ".." in path.parts
                or path.as_posix() != name or path.suffix != ".h" or "\\" in name):
            raise PreparationError(f"Invalid toolchain header: {name}")
        source = root / path
        if not source.resolve().is_relative_to(root):
            raise PreparationError(f"Header outside GOROOT: {name}")
        try:
            data = source.read_bytes()
        except FileNotFoundError:
            if required:
                raise
            continue
        yield Path(os.path.relpath(path, "pkg/include")).as_posix(), data


def verify_builtin_headers(project, graph, build_go):
    """带源码重放时，用当前构建工具链复核图里实际用到的内置头。"""
    expected = graph.get("builtin_include_sha256", {})
    if not isinstance(expected, dict):
        raise PreparationError("invalid builtin_include_sha256")
    if not expected:
        return
    arch = load_json_dict(ANALYSIS_ASSETS_DIR / "architecture" / "amd64.json")
    with tempfile.TemporaryDirectory(prefix="plan9-replay-") as temp:
        directory = Path(temp)
        env = build_environment(project, directory, directory)
        launcher, _ = resolve_launcher(build_go, directory, env["PATH"])
        if launcher.is_relative_to(project):
            raise PreparationError("The Go launcher must be outside the migration project")
        root = run_go(launcher, ["env", "GOROOT"], directory, env, time.monotonic() + BUILD_TIMEOUT).strip()
        if not Path(root).is_absolute():
            raise PreparationError("expected an absolute GOROOT")
        actual = {name: sha256(data).hexdigest() for name, data in _toolchain_headers(Path(root), arch)
                  if name in expected}
    if expected != actual:
        raise PreparationError("builtin_include_sha256 changed; use the matching --build-go or extract the CPG again")


def digest_extractor(inputs, source):
    """编译缓存与已导出的分析证据共享同一份 Go 提取器输入清单。"""
    vendor = source / "vendor"
    files = [source / name for name in MODULE_FILES]
    if vendor.is_dir():
        files.extend(sorted(item for item in vendor.rglob("*") if item.is_file()))
    for path in files:
        inputs.update(path.relative_to(source).as_posix().encode() + b"\0")
        inputs.update(sha256(path.read_bytes()).digest())


def _stdlib_scalar_candidates(architecture):
    """读取架构资产登记的标准库具名标量候选：包路径 + 导出类型名 + 声明写的底层类型名。

    资产只提供候选资格；提取器必须在实际 GOROOT 内核验后才能补帧。
    形状不合法的登记直接拒绝构建，避免把模糊候选静默嵌入指纹。
    """
    candidates = architecture.get("stdlib_scalar_returns")
    if candidates is None:
        return []
    if not isinstance(candidates, list):
        raise PreparationError("Invalid stdlib_scalar_returns rules")
    result, seen = [], set()
    for item in candidates:
        if not isinstance(item, dict) or set(item) != {"package", "name", "underlying"}:
            raise PreparationError(f"Invalid stdlib scalar candidate: {item}")
        package, name, underlying = item["package"], item["name"], item["underlying"]
        if (not isinstance(package, str) or not re.fullmatch(r"[A-Za-z0-9._/-]+", package)
                or any(part in ("", ".", "..") for part in package.split("/"))):
            raise PreparationError(f"Invalid stdlib scalar candidate package: {item}")
        if not isinstance(name, str) or not re.fullmatch(r"[A-Z][A-Za-z0-9]*", name):
            raise PreparationError(f"Invalid stdlib scalar candidate name: {item}")
        if not isinstance(underlying, str) or not re.fullmatch(r"[a-z][A-Za-z0-9]*", underlying):
            raise PreparationError(f"Invalid stdlib scalar candidate underlying type: {item}")
        key = f"{package}.{name}"
        if key in seen:
            raise PreparationError(f"Duplicate stdlib scalar candidate: {item}")
        seen.add(key)
        result.append((package, name, underlying))
    return result


def prepare(project_root, work_dir, build_go, goproxy="off", gosumdb="off", force=False, *, scratch=None):
    """校验目录隔离性，命中最新缓存时直接复用，否则在临时目录中离线编译并原子发布 `plan9-cfg`。"""
    if not project_root.is_absolute() or not work_dir.is_absolute():
        raise PreparationError("--project-root and --work-dir must be absolute paths")
    if work_dir.is_symlink():
        raise PreparationError("--work-dir must not be a symlink")
    project = project_root.resolve(strict=True)
    work = work_dir.resolve()
    if not project.is_dir() or work.is_relative_to(project):
        raise PreparationError("The project must be a directory and the work directory must be outside it")
    if overlaps(project, work / "build" / "plan9-cfg"):
        raise PreparationError("The CFG helper output directory must be disjoint from the project")

    # 只读调用仍核对原工作区的工具链、头与源文件指纹，任何临时写入都放到调用方的空目录。
    output = work if scratch is None else scratch.resolve(strict=True)
    if scratch is not None and (overlaps(output, project) or overlaps(output, work)):
        raise PreparationError("Isolated helper directory must not overlap the project or work directory")
    output.mkdir(parents=True, exist_ok=True)
    build_dir = output_directory(output_directory(output, "build"), "plan9-cfg")
    destination = build_dir / "plan9-cfg"
    if destination.is_symlink() or (destination.exists() and not destination.is_file()):
        raise PreparationError(f"Expected a regular CFG helper output: {destination}")

    source = Path(__file__).resolve().parent
    receipt = build_dir / "inputs.sha256"
    deadline = time.monotonic() + BUILD_TIMEOUT
    with tempfile.TemporaryDirectory(prefix="prepare-", dir=build_dir) as temporary_path:
        temporary = Path(temporary_path)
        environment = build_environment(project, build_dir, temporary, goproxy, gosumdb)
        launcher, launcher_source = resolve_launcher(build_go, work, environment["PATH"])
        if project == launcher or project in launcher.parents:
            raise PreparationError("The Go launcher must be outside the migration project")

        # 离线构建时先快速校验 Go 版本，避免在 GOPROXY/GOSUMDB 关闭时触发隐晦报错。
        launcher_environment = dict(environment)
        launcher_environment["GOTOOLCHAIN"] = "local"
        launcher_version_str = run_go(
            launcher, ["version"], temporary, launcher_environment, deadline,
        ).strip()
        if version_key(launcher_version_str) < version_key(MIN_GO_VERSION):
            raise PreparationError(
                f"Go launcher {launcher} ({launcher_version_str}) is older than {MIN_GO_VERSION}; "
                "pass --build-go pointing at any installed Go >= 1.23 binary"
            )

        go_info = json.loads(run_go(
            launcher, ["env", "-json", "GOROOT", "GOVERSION", "GOOS", "GOARCH", "GOHOSTOS", "GOHOSTARCH"],
            temporary, environment, deadline,
        ))
        if version_key(go_info["GOVERSION"]) < version_key(MIN_GO_VERSION):
            raise PreparationError(f"Expected Go >= {MIN_GO_VERSION}, found {go_info['GOVERSION']}")
        if (go_info["GOOS"], go_info["GOARCH"]) != (go_info["GOHOSTOS"], go_info["GOHOSTARCH"]):
            raise PreparationError("CFG helper must be built for the Go host platform")

        # 内置头仅取自隔离构建所用的 Go 工具链。go_asm.h 的布局由目标包生成，不提供占位定义。
        arch = ANALYSIS_ASSETS_DIR / "architecture" / "amd64.json"
        architecture = load_json_dict(arch)
        headers = ["package main", "func init() {"]
        goroot = Path(go_info["GOROOT"])
        if not goroot.is_absolute():
            raise PreparationError("expected an absolute GOROOT")
        # 固定为同一物理根。工具链软链接换向后，旧提取器不能跟随新 SDK 取证。
        goroot = goroot.resolve(strict=True)
        for name, data in _toolchain_headers(goroot, architecture):
            content = json.dumps(data.decode("utf-8"), ensure_ascii=False)
            headers.append(f'builtinHeaders[{json.dumps(name)}] = {content}')
        # Go 工具链把少数向量比较的末位裸常量改成立即数。与内置头一起计入缓存摘要。
        bare = architecture.get("bare_tail_immediate")
        if (not isinstance(bare, list) or not bare
                or not all(isinstance(op, str) and re.fullmatch(r"[A-Z][A-Z0-9]*", op) for op in bare)
                or len(set(bare)) != len(bare)):
            raise PreparationError(f"Invalid bare_tail_immediate rules: {arch}")
        headers.extend(f'bareTailImmediate["{op}"] = true' for op in sorted(bare))
        for alias, register in sorted(go_register_aliases(architecture).items()):
            headers.append(f'amd64RegisterAliases[{json.dumps(alias)}] = {json.dumps(register)}')
        # SDK 根与受限候选进入生成的 headers.go：-trimpath 构建抹掉运行时 GOROOT，
        # 提取器据构建时记录的根定位标准库源码；候选随 headers.go 字节进入缓存指纹。
        headers.append(f'builtinGOROOT = {json.dumps(goroot.as_posix())}')
        for package, name, underlying in _stdlib_scalar_candidates(architecture):
            headers.append(
                f'stdScalarCandidates[{json.dumps(package)}] = append(stdScalarCandidates[{json.dumps(package)}], '
                f'stdScalarCandidate{{Name: {json.dumps(name)}, Underlying: {json.dumps(underlying)}}})'
            )
        (temporary / "headers.go").write_text("\n".join([*headers, "}", ""]), encoding="utf-8")

        # 缓存必须与当前宿主工具链、头内容和提取器来源一致。
        inputs = sha256(json.dumps(go_info, sort_keys=True).encode())
        inputs.update((temporary / "headers.go").read_bytes())
        vendor = source / "vendor"
        digest_extractor(inputs, source)
        fingerprint = inputs.hexdigest()
        result = {
            "status": "available", "binary": str(destination), "go_version": go_info["GOVERSION"],
            "go_launcher": str(launcher), "go_source": launcher_source,
            "host": f"{go_info['GOHOSTOS']}/{go_info['GOHOSTARCH']}",
        }
        # 同一次只读核验会多次检查汇编和 Go 构建条件。允许复用本次临时目录中刚构建的同指纹工具。
        existing = work / "build" / "plan9-cfg" / destination.name
        for binary in (existing, destination) if scratch is not None else (existing,):
            saved = binary.with_name(receipt.name)
            if (not force and binary.resolve() == binary and binary.is_file() and os.access(binary, os.X_OK)
                    and not saved.is_symlink() and saved.is_file() and saved.read_bytes() == fingerprint.encode()):
                return dict(result, binary=str(binary), cached=True)
        (temporary / receipt.name).write_text(fingerprint, encoding="ascii")
        for name in MODULE_FILES:
            shutil.copyfile(source / name, temporary / name)
        vendored = vendor.is_dir()
        if vendored:
            shutil.copytree(vendor, temporary / "vendor")
        fresh_binary = temporary / "plan9-cfg"
        run_go(
            launcher,
            ["build", "-mod=vendor" if vendored else "-mod=readonly",
             "-trimpath", "-buildvcs=false", "-o", str(fresh_binary), "."],
            temporary, environment, deadline,
        )
        for name in ("go.mod", "go.sum"):
            if (source / name).read_bytes() != (temporary / name).read_bytes():
                raise PreparationError(f"Go changed the pinned CFG helper {name}")
        if fresh_binary.is_symlink() or not fresh_binary.is_file() or not os.access(fresh_binary, os.X_OK):
            raise PreparationError("Go produced no executable CFG helper")
        if destination.is_symlink():
            raise PreparationError(f"CFG helper output must not be a symlink: {destination}")
        os.replace(fresh_binary, destination)
        os.replace(temporary / receipt.name, receipt)

    return result


def classify_constraints(project_root, work_dir, build_go, files, *, tags="", go_version="",
                         amd64_level=1, cgo=False, timeout=300, scratch=None, extractor=None):
    """用提取器 `-classify` 模式按真实 `go/build` 上下文批量判定候选 `.s` 文件的架构归属。

    复用 `prepare` 的离线构建与缓存，一次进程判定全部候选，不按文件启动进程。
    返回 `{"verdicts": {相对路径: 判定}, "reasons": {相对路径: 原因},
    "active": {相对路径: {"amd64": bool, "arm64": bool, "neutral": bool}}, "context": {...}}`：
    判定取值 amd64/arm64/shared/inactive/unknown。`active` 只保留 go/build 完成判定
    的真实布尔值，不从 verdict 反推。缺字段、判定失败或未返回的文件进入 `reasons`，
    不得用于判定本构建不生效。
    `.s` 还会复核同目录生产 Go 文件。纯汇编保留文件探针结果，不能把仅有生成器
    或回退函数当成排除原始汇编的证据。非汇编候选仍只检查自身构建约束。
    `context` 记录本次判定实际使用的 go 启动器、Go 版本、显式请求的版本（空串表示
    沿用工具链默认）、标签、架构等级与 cgo，供调用方在报告里标注判定上下文
    （与实际构建参数的差异须可复核、可重扫）。
    用已准备的 extractor 和指定 go_version 分类时额外返回 source_sha256，供同包提取核对原始字节。
    构建或判定失败抛 `PreparationError`；调用方据此显式降级为待确认，不得把 unknown 静默当作无需迁移。
    """
    empty = {"verdicts": {}, "reasons": {}, "active": {}, "context": {}}
    requested = sorted(set(files))
    if not requested:
        return empty
    # 已有提取器时，文件选择和正式解析必须使用同一二进制与版本。
    if extractor is not None:
        if not go_version:
            raise PreparationError("prebuilt classification requires the effective Go version")
        built = {"binary": str(extractor)}
    else:
        built = prepare(project_root, work_dir, build_go, scratch=scratch)
    goversion = go_version or built.get("go_version") or ""
    command = [built["binary"], "-root", str(project_root), "-classify",
               "-tags", tags, "-amd64-level", str(amd64_level)]
    if goversion:
        command.extend(("-go-version", goversion))
    if cgo:
        command.append("-cgo")
    for name in requested:
        command.extend(("-classify-file", name))
    environment = isolated_go_environment()
    environment.update(GOOS="linux", GOARCH="amd64")
    process = subprocess.run(command, capture_output=True, check=False, timeout=timeout, env=environment)
    if process.returncode:
        detail = process.stderr.decode("utf-8", errors="replace").strip()
        raise PreparationError("constraint classify failed (exit %d)%s" % (
            process.returncode, f": {detail}" if detail else ""))
    try:
        result = json.loads(process.stdout)
        entries = result.get("classifications") if isinstance(result, dict) else None
    except ValueError as error:
        raise PreparationError(f"constraint classify output is not JSON: {error}") from error
    if not isinstance(entries, list):
        raise PreparationError("constraint classify output is missing classifications")
    wanted = set(requested)
    verdicts, reasons, active, digests = {}, {}, {}, {}
    arches = ("amd64", "arm64", "neutral")
    for entry in entries:
        name = entry.get("file") if isinstance(entry, dict) else None
        if not isinstance(name, str) or name not in wanted:
            continue
        if name in verdicts:
            verdicts[name] = "unknown"
            reasons[name] = "classify returned duplicate judgments"
            active.pop(name, None)
            continue
        verdict = entry.get("verdict")
        probe = entry.get("active")
        errors = entry.get("errors")
        verdicts[name] = "unknown"
        if isinstance(errors, dict) and errors:
            # 不同架构的探针可能返回相同的错误，只展示一次。
            reasons[name] = "; ".join(dict.fromkeys(str(errors[key]) for key in sorted(errors)))
        elif errors is not None and not isinstance(errors, dict):
            reasons[name] = "classify returned invalid errors"
        elif verdict not in ("amd64", "arm64", "shared", "inactive"):
            reasons[name] = "classify could not determine build activity"
        elif not isinstance(probe, dict) or any(type(probe.get(arch)) is not bool for arch in arches):
            reasons[name] = "classify returned incomplete or invalid build activity"
        else:
            if extractor is not None:
                digests[name] = entry.get("sha256")
            verdicts[name] = verdict
            active[name] = {arch: probe[arch] for arch in arches}
    for name in requested:
        if name not in verdicts:
            verdicts[name] = "unknown"
            reasons[name] = "classify returned no verdict"
    return {
        "verdicts": verdicts, "reasons": reasons, "active": active,
        **({"source_sha256": digests} if extractor is not None else {}),
        "context": {"go_bin": str(built.get("go_launcher") or build_go or ""), "go_version": goversion,
                    "go_version_requested": go_version,
                    "tags": tags, "amd64_level": amd64_level, "cgo": cgo},
    }


def main():
    """命令行入口：构建或复用 `plan9-cfg` 二进制并输出 JSON 状态。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-root", type=Path, required=True)
    parser.add_argument("--work-dir", type=Path, required=True)
    parser.add_argument("--build-go", help="Go launcher path (default: go on PATH); pass the bin/go of a pre-downloaded Go >= 1.23 toolchain tarball for offline builds")
    parser.add_argument("--goproxy", default="off", help="Helper-module GOPROXY (default: off for vendored offline builds)")
    parser.add_argument("--gosumdb", default="off", help="Helper-module GOSUMDB (default: off for vendored offline builds)")
    parser.add_argument("--force", action="store_true", help="Rebuild plan9-cfg even if a cached up-to-date binary exists")
    args = parser.parse_args()
    try:
        result = prepare(args.project_root, args.work_dir, args.build_go, args.goproxy, args.gosumdb, force=args.force)
    except (OSError, ValueError, KeyError, RuntimeError) as error:
        print(json.dumps({"status": "unavailable", "binary": None, "message": str(error)}))
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
