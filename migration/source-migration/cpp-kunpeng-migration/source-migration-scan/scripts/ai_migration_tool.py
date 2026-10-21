#!/usr/bin/env python3
"""阶段 4：查找、下载和调用 Kunpeng AI Migration Tool。"""

import argparse
import http.client
import json
import os
from pathlib import Path, PurePosixPath
import platform
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

TOOL_NAME = "ai-migration"
PACKAGE_RE = re.compile(r"DevKit-AI-Migration-Tool-(?P<version>[0-9A-Za-z][0-9A-Za-z.]*)-Linux-Kunpeng")
VERSION_RE = re.compile(r"[0-9A-Za-z][0-9A-Za-z.]{0,31}")
DEFAULT_VERSION = "26.2.T5"
DEFAULT_BASE = "https://kunpeng-repo.obs.cn-north-4.myhuaweicloud.com/Kunpeng%20DevKit"
PORTAL_URL = "https://kunpeng-community.rnd.huawei.com/zh/developer/devkit/downloadNew"
BUILD_FLAGS = {"bazel": "bazel", "cmake": "cmake", "make": "make", "automake": "make", "blade": "blade", "scons": "other", "other": "other"}
EM_AARCH64 = 183
MAX_ARCHIVE_BYTES = 2 * 1024 ** 3
PATH_NAME = "ai_migration_path.txt"
EXIT_OK, EXIT_ERROR, EXIT_ARGS, EXIT_NOT_FOUND = 0, 1, 2, 3
EXIT_DOWNLOAD, EXIT_EXTRACT, EXIT_VERIFY, EXIT_SCAN, EXIT_SUMMARY = 4, 5, 6, 7, 8
EXIT_NOT_READY = 125


class ToolError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def scrub(text):
    text = re.sub(r"(https?://)[^/\s@]+@", r"\1[redacted]@", str(text))
    return re.sub(r"(?i)([?&](?:token|password|secret|access_token)=)[^&\s]+", r"\1[redacted]", text)


def atomic_write_text(path, content):
    path = Path(path)
    if path.is_symlink():
        raise ValueError("refusing to overwrite a symbolic link: %s" % path)
    fd, tmp = tempfile.mkstemp(prefix=".%s-" % path.name, dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def prepare_work_dir(work_dir):
    work = Path(work_dir).expanduser().resolve()
    work.mkdir(parents=True, exist_ok=True)
    for name in ("reports", "logs", "downloads"):
        folder = work / name
        if folder.is_symlink():
            raise ValueError("work directory outputs must not be symbolic links: %s" % folder)
        folder.mkdir(exist_ok=True)
    with tempfile.TemporaryFile(dir=work):
        pass
    return work


def validate_project(project_root, work):
    project = Path(project_root).expanduser().resolve(strict=True)
    if not project.is_dir():
        raise ValueError("project-root must be an existing directory")
    if _inside(project, work) or _inside(work, project):
        raise ValueError("work-dir must be outside and must not contain project-root")
    return project


def _inside(root, target):
    try:
        Path(target).resolve().relative_to(Path(root).resolve())
        return True
    except ValueError:
        return False


def version_key(text):
    m = PACKAGE_RE.search(str(text))
    ver = m.group("version") if m else str(text)
    return [(0, int(t), "") if t.isdigit() else (1, 0, t) for t in re.findall(r"\d+|[A-Za-z]+", ver)]


def package_version(path):
    for part in reversed(Path(path).parts):
        m = PACKAGE_RE.fullmatch(part)
        if m:
            return m.group("version")
    return None


def elf_machine(path):
    with Path(path).open("rb") as h:
        hdr = h.read(20)
    if len(hdr) < 20 or hdr[:4] != b"\x7fELF":
        return None
    return int.from_bytes(hdr[18:20], "little" if hdr[5] == 1 else "big")


def host_is_aarch64():
    return platform.system() == "Linux" and platform.machine().lower() in ("aarch64", "arm64")


def check_binary(path):
    if path.name != TOOL_NAME or not path.is_file():
        return "not_found"
    if elf_machine(path) != EM_AARCH64:
        return "not_aarch64_elf"
    if not host_is_aarch64():
        return "host_arch_mismatch"
    return None


def verify_binary(binary, work, timeout):
    path = Path(binary).expanduser()
    if path.is_dir():
        path = path / TOOL_NAME
    path = path.resolve() if path.exists() else path
    reason = check_binary(path)
    if reason:
        detail = {"reason": reason, "path": str(path)}
        if reason == "host_arch_mismatch":
            detail["host"] = "%s/%s" % (platform.system(), platform.machine())
        return False, detail
    if not os.access(path, os.X_OK):
        try:
            path.chmod(path.stat().st_mode | 0o100)
        except OSError as exc:
            return False, {"reason": "not_executable", "path": str(path), "error": str(exc)}
    log_path = work / "logs" / "ai-migration-help.log"
    code = stream_command([str(path), "porting", "src-mig", "--help"], log_path, None, timeout)
    if code != 0:
        return False, {"reason": "help_failed", "path": str(path), "returncode": code, "log_path": str(log_path)}
    return True, {"path": str(path)}


def local_candidates(work):
    ordered, found = [], set()
    env_dir = os.environ.get("AI_MIGRATION_DIR")
    if env_dir:
        ordered.append(("env", Path(env_dir).expanduser() / TOOL_NAME))
    for pat in ("DevKit-AI-Migration-Tool-*-Linux-Kunpeng/" + TOOL_NAME,
                "*/DevKit-AI-Migration-Tool-*-Linux-Kunpeng/" + TOOL_NAME,
                "*/*/DevKit-AI-Migration-Tool-*-Linux-Kunpeng/" + TOOL_NAME):
        for p in work.glob(pat):
            if not any(pt.startswith(".") for pt in p.relative_to(work).parts):
                found.add(p)
    ordered.extend(("work_dir", p) for p in sorted(found, key=version_key, reverse=True))
    seen, unique = set(), []
    for src, p in ordered:
        k = os.path.normcase(str(p.absolute()))
        if k not in seen:
            seen.add(k)
            unique.append((src, p))
    return unique


def download_url(version, base):
    if not VERSION_RE.fullmatch(version) or ".." in version:
        raise ValueError("invalid AI_MIGRATION_TOOL_VERSION: %r" % version)
    parsed = urllib.parse.urlsplit(base)
    if parsed.scheme != "https" or not parsed.netloc or "@" in parsed.netloc or parsed.query or parsed.fragment:
        raise ValueError("download base must be an https URL without credentials, query or fragment")
    archive = "DevKit-AI-Migration-Tool-%s-Linux-Kunpeng.tar.gz" % version
    folder = urllib.parse.quote("Kunpeng DevKit %s" % version)
    return "%s/%s/%s" % (base.rstrip("/"), folder, archive), archive


def download(url, dest, timeout, retries):
    if dest.is_symlink():
        raise ValueError("refusing to overwrite a symbolic link: %s" % dest)
    part = dest.with_name(dest.name + ".part")
    errors = []
    for attempt in range(1, retries + 2):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "cpp-kunpeng-migration"})
            with urllib.request.urlopen(req, timeout=timeout) as resp, part.open("wb") as out:
                expected = resp.headers.get("Content-Length")
                received = 0
                for chunk in iter(lambda: resp.read(1048576), b""):
                    received += len(chunk)
                    if received > MAX_ARCHIVE_BYTES:
                        raise ValueError("archive exceeds %d bytes" % MAX_ARCHIVE_BYTES)
                    out.write(chunk)
            if expected and expected.isdigit() and int(expected) != received:
                raise ValueError("incomplete download: %d of %s bytes" % (received, expected))
            os.replace(part, dest)
            return {"ok": True, "attempts": attempt}
        except (OSError, ValueError, http.client.HTTPException) as exc:
            errors.append(scrub("attempt %d: %s" % (attempt, exc)))
            if part.exists():
                part.unlink()
            if isinstance(exc, urllib.error.HTTPError) and 400 <= exc.code < 500:
                break
            if attempt <= retries:
                time.sleep(min(2 ** attempt, 10))
    return {"ok": False, "attempts": len(errors), "errors": errors}


def safe_extract(archive, staging):
    with tarfile.open(archive, "r:gz") as tar:
        members = tar.getmembers()
        for m in members:
            name = PurePosixPath(m.name)
            if name.is_absolute() or ".." in name.parts or not _inside(staging, staging / name):
                raise ToolError(EXIT_EXTRACT, "unsafe archive member path: %s" % m.name)
            if m.isdev() or m.isfifo():
                raise ToolError(EXIT_EXTRACT, "unsupported archive member type: %s" % m.name)
            if m.issym():
                link = PurePosixPath(m.linkname)
                if link.is_absolute() or not _inside(staging, staging / name.parent / link):
                    raise ToolError(EXIT_EXTRACT, "symlink escapes package: %s" % m.name)
            if m.islnk():
                link = PurePosixPath(m.linkname)
                if link.is_absolute() or ".." in link.parts:
                    raise ToolError(EXIT_EXTRACT, "hard link escapes package: %s" % m.name)
        if hasattr(tarfile, "data_filter"):
            tar.extractall(staging, members=members, filter="data")
        else:
            tar.extractall(staging, members=members)


def install_package(archive, work):
    staging = Path(tempfile.mkdtemp(prefix=".ai-migration-extract-", dir=work))
    try:
        try:
            safe_extract(archive, staging)
        except (tarfile.TarError, EOFError, OSError) as exc:
            raise ToolError(EXIT_EXTRACT, "extract failed: %s" % exc) from exc
        bins = sorted((p for pat in (TOOL_NAME, "*/" + TOOL_NAME, "*/*/" + TOOL_NAME)
                       for p in staging.glob(pat) if p.is_file()), key=lambda p: len(p.parts))
        if not bins:
            raise ToolError(EXIT_EXTRACT, "archive does not contain %s" % TOOL_NAME)
        src = bins[0].parent
        if src == staging or not PACKAGE_RE.fullmatch(src.name):
            name = archive.name[:-7] if archive.name.endswith(".tar.gz") else archive.stem
            if not PACKAGE_RE.fullmatch(name):
                name = "DevKit-AI-Migration-Tool-unknown-Linux-Kunpeng"
        else:
            name = src.name
        target = work / name
        if target.exists() or target.is_symlink():
            target.rename(work / ("%s.bak-%s" % (name, time.strftime("%Y%m%d%H%M%S"))))
        shutil.move(str(src), str(target))
        return target / TOOL_NAME
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def write_path_file(work, binary):
    binary = Path(binary).resolve()
    atomic_write_text(work / "reports" / PATH_NAME,
                      "export AI_MIGRATION_DIR=%s\nexport AI_MIGRATION_BIN=%s\n"
                      % (shlex.quote(str(binary.parent)), shlex.quote(str(binary))))


def ensure(args):
    work = prepare_work_dir(args.work_dir)
    version = args.version or os.environ.get("AI_MIGRATION_TOOL_VERSION") or DEFAULT_VERSION
    base = args.download_base or os.environ.get("AI_MIGRATION_TOOL_DOWNLOAD_BASE") or DEFAULT_BASE
    url, archive_name = download_url(version, base)
    attempts, accepted = [], {}
    path_file = work / "reports" / PATH_NAME

    def accept(src, binary):
        ok, detail = verify_binary(binary, work, args.timeout)
        attempts.append(dict(detail, source=src))
        if ok:
            write_path_file(work, detail["path"])
            accepted.update(source=src, binary=detail["path"])
        return ok

    def finish(code, message=None):
        if code == EXIT_OK:
            b = Path(accepted["binary"])
            return code, {"execution_status": "ready", "source": accepted["source"],
                          "version": package_version(b.parent), "ai_migration_dir": str(b.parent),
                          "binary": str(b), "path_file": str(path_file)}
        if path_file.is_file() and not path_file.is_symlink():
            path_file.unlink()
        return code, {"execution_status": "failed", "error_code": code, "error": message,
                      "attempts": attempts[-5:], "download_url": scrub(url),
                      "next_actions": ["provide_path", "download", "abort"], "portal": PORTAL_URL}

    if args.tool_dir:
        if accept("user", Path(args.tool_dir).expanduser() / TOOL_NAME):
            return finish(EXIT_OK)
        return finish(EXIT_VERIFY, "用户提供的工具包校验失败：%s" % attempts[-1]["reason"])
    if not args.archive and any(accept(src, p) for src, p in local_candidates(work)):
        return finish(EXIT_OK)
    if args.archive:
        try:
            binary = install_package(Path(args.archive).expanduser().resolve(strict=True), work)
        except (ToolError, OSError) as exc:
            attempts.append({"source": "archive", "reason": "extract_failed", "error": str(exc)})
            return finish(EXIT_EXTRACT, "工具包解压失败：%s" % exc)
        return finish(EXIT_OK) if accept("archive", binary) else finish(EXIT_VERIFY, "工具包校验失败：%s" % attempts[-1]["reason"])
    if args.no_download:
        return finish(EXIT_NOT_FOUND, "本地未找到可用的 AI Migration Tool")
    if not host_is_aarch64():
        return finish(EXIT_VERIFY, "当前主机不是 Linux aarch64（%s/%s）" % (platform.system(), platform.machine()))
    dest = work / "downloads" / archive_name
    res = download(url, dest, args.download_timeout, args.retries)
    if not res["ok"]:
        attempts.append({"source": "download", "reason": "download_failed", "errors": res["errors"]})
        return finish(EXIT_DOWNLOAD, "默认直链下载失败：%s" % (res["errors"][-1] if res["errors"] else "unknown"))
    try:
        binary = install_package(dest, work)
    except ToolError as exc:
        attempts.append({"source": "download", "reason": "extract_failed", "error": str(exc)})
        return finish(EXIT_EXTRACT, "工具包解压失败：%s" % exc)
    return finish(EXIT_OK) if accept("download", binary) else finish(EXIT_VERIFY, "下载的工具包校验失败：%s" % attempts[-1]["reason"])


def ready_binary(work):
    path_file = work / "reports" / PATH_NAME
    values = {}
    if path_file.is_file():
        for line in path_file.read_text(encoding="utf-8").splitlines():
            parts = shlex.split(line)
            if len(parts) == 2 and parts[0] == "export" and "=" in parts[1]:
                k, v = parts[1].split("=", 1)
                values[k] = v
    binary = values.get("AI_MIGRATION_BIN")
    if not binary:
        raise ToolError(EXIT_NOT_READY, "AI Migration Tool 未就绪，请先执行 ensure")
    reason = check_binary(Path(binary))
    if reason:
        raise ToolError(EXIT_NOT_READY, "已记录的工具包不可用（%s），请重新执行 ensure" % reason)
    return Path(binary)


def tool_env(binary):
    env = os.environ.copy()
    env["AI_MIGRATION_DIR"] = str(binary.parent)
    return env


def run(args):
    work = prepare_work_dir(args.work_dir)
    binary = ready_binary(work)
    tool_args = list(args.tool_args)
    if tool_args and tool_args[0] == "--":
        tool_args = tool_args[1:]
    if not tool_args:
        raise ValueError("run requires ai-migration arguments after --")
    sys.stdout.flush()
    proc = subprocess.run([str(binary)] + tool_args, env=tool_env(binary), shell=False, check=False)
    return 128 - proc.returncode if proc.returncode < 0 else proc.returncode


def scan(args):
    work = prepare_work_dir(args.work_dir)
    project = validate_project(args.project_root, work)
    binary = ready_binary(work)
    system = (args.build_system or detected_build_system(work, project) or "").lower()
    if system not in BUILD_FLAGS:
        raise ValueError("build system is unknown; pass --build-system (%s)" % "|".join(sorted(BUILD_FLAGS)))
    threads = args.threads if args.threads is not None else max(1, (os.cpu_count() or 2) // 2)
    report_dir = new_report_dir(work)
    summary_json = work / "reports" / "devkit_summary.json"
    archive_summary(summary_json, report_dir / "previous-devkit_summary.json")
    scan_log = work / "reports" / "devkit-scan.log"
    summary_log = work / "logs" / "devkit-summary.log"
    env = tool_env(binary)
    summary = {"status": "running", "build_system": system, "build_flag": BUILD_FLAGS[system],
               "threads": threads, "report_dir": str(report_dir), "scan_log": str(scan_log)}
    summary["scan_returncode"] = stream_command(
        [binary, "porting", "src-mig", "-i", project, "-b", BUILD_FLAGS[system],
         "-r", "all", "-np", threads, "-o", report_dir], scan_log, env, args.scan_timeout)
    if summary["scan_returncode"] != 0:
        summary.update(status="scan_failed", log_tail=log_tail(scan_log))
        return EXIT_SCAN, summary
    summary["summary_log"] = str(summary_log)
    summary["summary_returncode"] = stream_command(
        [binary, "source-migration", "scan", report_dir, "--work-dir", work], summary_log, env, args.scan_timeout)
    if summary["summary_returncode"] != 0:
        archive_summary(summary_json, report_dir / "failed-devkit_summary.json")
        summary.update(status="summary_failed", log_tail=log_tail(summary_log))
        return EXIT_SUMMARY, summary
    try:
        if not (report_dir / "summary.txt").is_file():
            raise ValueError("本次汇总未生成 summary.txt")
        if summary_json.is_symlink():
            raise ValueError("摘要输出不能为符号链接")
        with summary_json.open(encoding="utf-8-sig") as h:
            if not isinstance(json.load(h), dict):
                raise ValueError("本次摘要 JSON 根节点不是对象")
    except (OSError, ValueError) as exc:
        archive_summary(summary_json, report_dir / "failed-devkit_summary.json")
        summary.update(status="summary_failed", error=str(exc), log_tail=log_tail(summary_log))
        return EXIT_SUMMARY, summary
    summary.update(status="completed", summary_txt=str(report_dir / "summary.txt"), summary_json=str(summary_json))
    return EXIT_OK, summary


def archive_summary(path, destination):
    if path.is_symlink() or path.exists():
        path.rename(destination)


def stream_command(argv, log_path, env, timeout):
    argv = [str(i) for i in argv]
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("wb") as log:
        log.write(("$ %s\n" % scrub(" ".join(shlex.quote(i) for i in argv))).encode("utf-8"))
        log.flush()
        try:
            proc = subprocess.run(argv, env=env, stdin=subprocess.DEVNULL, stdout=log,
                                  stderr=subprocess.STDOUT, timeout=timeout, shell=False, check=False)
        except subprocess.TimeoutExpired:
            log.write(b"\n[ai_migration_tool] command timed out\n")
            return 124
        except OSError as exc:
            log.write(("\n[ai_migration_tool] %s\n" % exc).encode("utf-8"))
            return 126
    return 128 - proc.returncode if proc.returncode < 0 else proc.returncode


def detected_build_system(work, project):
    path = work / "reports" / "environment_result.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig")) if path.is_file() else {}
        if data.get("execution_status") != "completed" or not isinstance(data.get("project_root"), str):
            return None
        if Path(data["project_root"]).expanduser().resolve() != project.resolve():
            return None
        return (data.get("build_system") or {}).get("selected")
    except (OSError, ValueError, AttributeError, TypeError):
        return None


def new_report_dir(work):
    stamp = time.strftime("%Y%m%d%H%M%S")
    for idx in range(100):
        p = work / "reports" / ("devkit-%s%s" % (stamp, "-%d" % idx if idx else ""))
        try:
            p.mkdir()
            return p
        except FileExistsError:
            continue
    raise OSError("cannot allocate a new report directory under %s" % (work / "reports"))


def log_tail(path, lines=20):
    try:
        with Path(path).open("rb") as h:
            h.seek(max(0, Path(path).stat().st_size - 4096))
            text = h.read().decode("utf-8", errors="replace")
    except OSError:
        return []
    return scrub(text).splitlines()[-lines:]


def parser():
    cmd = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = cmd.add_subparsers(dest="command", required=True)
    ensure_cmd = sub.add_parser("ensure", help="查找、下载并校验工具包")
    ensure_cmd.add_argument("--work-dir", required=True)
    ensure_cmd.add_argument("--tool-dir")
    ensure_cmd.add_argument("--archive")
    ensure_cmd.add_argument("--version")
    ensure_cmd.add_argument("--download-base")
    ensure_cmd.add_argument("--no-download", action="store_true")
    ensure_cmd.add_argument("--download-timeout", type=float, default=60)
    ensure_cmd.add_argument("--retries", type=int, default=2)
    ensure_cmd.add_argument("--timeout", type=float, default=30)
    scan_cmd = sub.add_parser("scan", help="执行源码扫描并汇总报告")
    scan_cmd.add_argument("--project-root", required=True)
    scan_cmd.add_argument("--work-dir", required=True)
    scan_cmd.add_argument("--build-system")
    scan_cmd.add_argument("--threads", type=int)
    scan_cmd.add_argument("--scan-timeout", type=float)
    run_cmd = sub.add_parser("run", help="透传调用 ai-migration")
    run_cmd.add_argument("--work-dir", required=True)
    run_cmd.add_argument("tool_args", nargs=argparse.REMAINDER)
    return cmd


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    args = parser().parse_args(argv)
    out = sys.stderr if args.command == "run" else sys.stdout
    try:
        for name in ("timeout", "download_timeout", "scan_timeout"):
            val = getattr(args, name, None)
            if val is not None and val <= 0:
                raise ValueError("%s must be positive" % name.replace("_", "-"))
        if getattr(args, "threads", None) is not None and args.threads < 1:
            raise ValueError("threads must be at least 1")
        if not 0 <= getattr(args, "retries", 0) <= 5:
            raise ValueError("retries must be between 0 and 5")
        if args.command == "run":
            return run(args)
        code, summary = ensure(args) if args.command == "ensure" else scan(args)
    except ToolError as exc:
        code, summary = exc.code, {"execution_status": "failed", "error_code": exc.code, "error": str(exc)}
    except ValueError as exc:
        code, summary = EXIT_ARGS, {"execution_status": "failed", "error_code": EXIT_ARGS, "error": str(exc)}
    except Exception as exc:
        code, summary = EXIT_ERROR, {"execution_status": "failed", "error_code": EXIT_ERROR, "error": scrub(exc)}
    print(json.dumps(summary, ensure_ascii=False), file=out)
    return code


if __name__ == "__main__":
    sys.exit(main())
