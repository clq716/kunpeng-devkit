#!/usr/bin/env python3
"""RPM 包跨版本兼容性验证 (按 RPM 文件, 逐文件出报告)。

与 verify_all.py 的区别:
  - verify_all.py: 去重到 (name, arch) 最新版 + 组安装, 198 个目标, report_<包名>.md
  - verify_all_files.py: 每个 RPM 文件一个报告, 680 个文件, report_<file_stem>.md
    (file_stem = 文件名去掉 .rpm, 唯一区分同包不同版本)

验证目标 (vm_config.yaml 的 `mode` 或 OE_VM_MODE, 与 verify_all.py 一致):
  local_vm : 本机 QEMU 虚拟机 (默认); remote : SSH 直连远端目标 OS 服务器。

报告命名: report_<file_stem>.md / results_<file_stem>.json
断点续传: report_<file_stem>.md 已存在则跳过
.src.rpm: 本地生成跳过报告 (源码包非二进制安装目标, dnf install 不适用)
复用: 若已有 results_<包名>.json 且其 result.rpms[0].file == 当前 file, 复用 result

用法:
  python3 verify_all_files.py                       # 全量 (跳过已完成)
  python3 verify_all_files.py --reuse-only          # 只做复用+src, 不跑目标验证
  python3 verify_all_files.py --limit 5             # 验证部分只做前 5 个
  python3 verify_all_files.py --range 1:50          # 截取仓库清单第 1~50 个软件包再构建计划
  python3 verify_all_files.py --range 50:100        # 截取仓库清单第 50~100 个软件包再构建计划
  python3 verify_all_files.py --new-run             # 新建时间戳目录并拷贝上一会话数据文件
  python3 verify_all_files.py atop-2.7.1-4.mt.aarch64  # 只处理指定 file_stem

报告目录为时间戳目录 `reports_YYYYMMDD_HHMM/` (精确到分), 由 fetch_packages
新建, 本脚本默认复用该目录; `--new-run` 强制新建并从上一会话拷贝数据文件。
也可用 OE_REPORTS_DIR 显式覆盖。
"""

import base64
import datetime
import json
import os
import re
import shlex
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import vm_exec
import vm_config  # vm_config.yaml 配置加载
import test_registry as reg
import report_dir  # 时间戳报告目录 (reports_YYYYMMDD_HHMM/)
import verify_all as va  # 复用 generate_report / gather_env / upload_assets 等

# 报告目录: 默认复用当前会话时间戳目录; --new-run 强制新建并从上一会话拷贝数据文件
REPORTS_DIR = report_dir.resolve()
PACKAGES_JSON = os.path.join(REPORTS_DIR, "packages.json")
CATALOG_JSON = os.path.join(REPORTS_DIR, "catalog.json")

REMOTE_RUNNER = "/tmp/oe_remote_runner.py"
REMOTE_ASSET_DIR = "/tmp/oe_verify_assets"

MIRROR_BASE = vm_config.mirror_base()
SOURCE_OS = vm_config.source_os()
TARGET_OS = vm_config.target_os()

# 单包验证超时 (秒): 超过则跳过, 最后统一重试
PER_PKG_TIMEOUT = 300       # 5 分钟
RETRY_TIMEOUT = 600         # 重试时放宽到 10 分钟
TIMED_OUT_FILE = os.path.join(REPORTS_DIR, "timed_out_stems.txt")


# --------------------------------------------------------------------------
# 数据加载
# --------------------------------------------------------------------------
def load_all_entries():
    """读取 packages.json, 返回全部条目 (不去重, 含 skip 项)。"""
    with open(PACKAGES_JSON, "r", encoding="utf-8") as f:
        data = json.load(f)
    return data.get("packages", []), data


def load_catalog_index():
    """catalog.json 按 file 与按 name 双索引 (best-effort)。"""
    idx_by_file = {}
    idx_by_name = {}
    if not os.path.exists(CATALOG_JSON):
        return idx_by_file, idx_by_name
    try:
        with open(CATALOG_JSON, "r", encoding="utf-8") as f:
            for e in json.load(f):
                if e.get("file"):
                    idx_by_file[e["file"]] = e
                n = e.get("name")
                if n and n not in idx_by_name:
                    idx_by_name[n] = e
    except Exception as e:
        print("[plan] 警告: 读取 catalog.json 失败 (%s)" % e)
    return idx_by_file, idx_by_name


def file_stem(filename):
    """文件名去掉 .rpm 后缀 (用于报告命名)。"""
    return re.sub(r"\.rpm$", "", filename)


def parse_pkg_name(filename):
    """从 RPM 文件名近似解析包名 (去 版本-release.arch.rpm)。"""
    m = re.match(r"^(.+?)-[0-9].*?\.(aarch64|noarch|x86_64)\.rpm$", filename)
    return m.group(1) if m else filename


# --------------------------------------------------------------------------
# 复用: 从已有 results_<包名>.json 查找
# --------------------------------------------------------------------------
def find_reuse(filename, pkg_name):
    """若已有 results_<pkg_name>.json 且其 result.rpms[0].file == filename, 返回 (result, env)。"""
    jp = os.path.join(REPORTS_DIR, "results_%s.json" % pkg_name)
    if not os.path.exists(jp):
        return None
    try:
        d = json.load(open(jp, encoding="utf-8"))
    except Exception:
        return None
    r = d.get("result")
    if not r:
        return None
    rpms = r.get("rpms") or []
    if rpms and rpms[0].get("file") == filename:
        return r, d.get("env", {})
    return None


# --------------------------------------------------------------------------
# 通用用例生成 (非 SPECIFIC 的包)
# --------------------------------------------------------------------------
def generic_tests(name, meta):
    """按 catalog 的 files 清单生成通用功能用例; 无 catalog 时退化为最小集。"""
    files = (meta or {}).get("files") or []
    bins = []
    for f in files:
        for pref in ("/usr/bin/", "/usr/sbin/", "/bin/", "/sbin/"):
            if f.startswith(pref):
                base = f[len(pref):].split("/")[0]
                if base and base not in bins:
                    bins.append(base)
                break
    tests = [
        {"name": "包已安装", "cmd": "rpm -q %s >/dev/null 2>&1" % shlex.quote(name), "timeout": 15},
        {"name": "文件列表非空", "cmd": "rpm -ql %s 2>/dev/null | grep -q ." % shlex.quote(name), "timeout": 15},
    ]
    for b in bins[:3]:
        tests.append({
            "name": "二进制可用: %s" % b,
            "cmd": "command -v %s >/dev/null 2>&1" % shlex.quote(b),
            "timeout": 10,
        })
    if not bins:
        sos = [f for f in files if f.endswith(".so") or ".so." in f.rsplit("/", 1)[-1]]
        if sos:
            for so in sos[:2]:
                tests.append({
                    "name": "库文件存在: %s" % os.path.basename(so),
                    "cmd": "test -f %s" % shlex.quote(so),
                    "timeout": 10,
                })
    return tests


def build_target(entry, catalog_by_file, catalog_by_name):
    """构造 remote_runner 需要的目标定义 (单文件)。"""
    filename = entry["file"]
    pkg_name = entry.get("name") or parse_pkg_name(filename)
    stem = file_stem(filename)

    spec = reg.SPECIFIC.get(pkg_name)
    if spec:
        tests = spec["tests"]
        category = spec.get("category", "")
        description = spec.get("description", "")
    else:
        meta = catalog_by_file.get(filename) or catalog_by_name.get(pkg_name)
        real_name = (meta or {}).get("name") or pkg_name
        tests = generic_tests(real_name, meta)
        category = ""
        description = (meta or {}).get("summary", "") or ""

    # 真实包名: 优先 catalog, 否则解析名
    meta = catalog_by_file.get(filename) or catalog_by_name.get(pkg_name)
    real_name = (meta or {}).get("name") or pkg_name

    return {
        "name": real_name,           # remote_runner 用此做 tmpdir / result.name
        "file_stem": stem,           # 报告文件名标识
        "category": category,
        "description": description,
        "mirror_base": MIRROR_BASE,
        "rpms": [filename],
        "pkg_names": [real_name],
        "tests": tests,
    }


# --------------------------------------------------------------------------
# .src.rpm 跳过报告
# --------------------------------------------------------------------------
def generate_src_report(entry, env_info):
    """源码包: 非二进制安装目标, 本地生成跳过报告 (不跑 VM)。"""
    filename = entry["file"]
    pkg_name = entry.get("name") or parse_pkg_name(filename)
    now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    lines = [
        "# %s -> %s 软件包兼容性验证报告 - " % (SOURCE_OS["name"], TARGET_OS["name"]) + pkg_name,
        "",
        "> 本报告由 `rpm-consistency-analysis` skill 自动生成。验证 %s 仓库中的 RPM 包能否在 %s (aarch64) 上正确安装并功能可用。" % (SOURCE_OS["name"], TARGET_OS["name"]),
        "",
        "## 环境信息",
        "",
        "| 项目 | 值 |",
        "|---|---|",
        "| 验证时间 | " + now + " |",
        "| 验证方式 | " + str(env_info.get("target", vm_config.target_desc())) + " |",
        "| 目标系统 | " + str(env_info.get("pretty", TARGET_OS["name"] + " aarch64")) + " |",
        "| 内核 | " + str(env_info.get("kernel", "-")) + " |",
        "| 架构 | " + str(env_info.get("arch", "aarch64")) + " |",
        "| RPM 版本 | " + str(env_info.get("rpm_ver", "-")) + " |",
        "| 源仓库 | " + MIRROR_BASE + " |",
        "",
        "## 一、总体结论",
        "",
        "- 验证文件: `" + filename + "`",
        "- 文件类型: **源码包 (.src.rpm)**",
        "- 结论: **跳过** - 源码包非二进制安装目标, `dnf install` 不适用",
        "",
        "## 二、说明",
        "",
        "`.src.rpm` 是 RPM 源码包, 包含源代码与 spec 文件, 用于在构建机上重新编译生成二进制 RPM, 而非直接在目标系统上安装运行。在目标 OS 上验证其兼容性的正确方式是:",
        "",
        "1. 安装编译工具链 (`gcc`/`rpmbuild`);",
        "2. `rpm -ivh <src.rpm>` 将源码与 spec 安装到 `/root/rpmbuild/`;",
        "3. `rpmbuild -bb SPECS/*.spec` 重新编译生成二进制 RPM;",
        "4. 再对生成的二进制 RPM 做安装/功能验证。",
        "",
        "由于源码包本身的[安装]不属于跨版本二进制兼容性验证范畴, 本报告标记为跳过。",
        "",
        "---",
        "",
        "*本报告与原始结果 JSON (`results_" + file_stem(filename) + ".json`) 保存在 `%s` 目录下。*" % REPORTS_DIR,
    ]
    return "\n".join(lines)


def src_result(entry):
    """源码包的精简 result (供 results JSON 存档)。"""
    filename = entry["file"]
    pkg_name = entry.get("name") or parse_pkg_name(filename)
    return {
        "name": pkg_name,
        "file_stem": file_stem(filename),
        "category": "源码包",
        "description": "源码包 (.src.rpm), 非二进制安装目标",
        "rpms": [{"file": filename, "url": MIRROR_BASE + filename,
                  "download": {"exit": 0}, "meta": None}],
        "install": None,
        "tests": [],
        "cleanup": None,
        "tests_total": 0,
        "tests_passed": 0,
        "tests_failed": 0,
        "overall": "skipped",
        "skip_reason": "源码包, 非二进制安装目标",
    }


# --------------------------------------------------------------------------
# 报告生成 (基于 verify_all.generate_report, 末尾引用 file_stem)
# --------------------------------------------------------------------------
def generate_report(result, env_info, stem):
    """生成单包 Markdown 报告, JSON 引用使用 file_stem。"""
    # 先用 verify_all.generate_report 生成主体, 再替换末尾 JSON 引用
    text = va.generate_report(result, env_info)
    # 末尾原为 results_<name>.json, 替换为 results_<stem>.json
    name = result.get("name", "?")
    text = text.replace(
        "results_%s.json" % name,
        "results_%s.json" % stem,
    )
    return text


# --------------------------------------------------------------------------
# SSH 执行 (复用 verify_all)
# --------------------------------------------------------------------------
def _b64(obj):
    return base64.b64encode(json.dumps(obj, ensure_ascii=False).encode("utf-8")).decode("ascii")


def _kill_stale_vm_procs():
    """超时后清理 VM 上残留的 remote_runner / dnf / rpm 子进程, 避免影响后续包。"""
    try:
        vm_exec.run_capture(
            "pkill -f oe_remote_runner.py 2>/dev/null; "
            "pkill -f 'dnf install' 2>/dev/null; "
            "pkill -f 'dnf remove' 2>/dev/null; "
            "pkill -f 'rpm -qpi' 2>/dev/null; "
            "true",
            deadline=30,
        )
    except Exception:
        pass


def verify_target(target, timeout=PER_PKG_TIMEOUT):
    """在 VM 上运行 remote_runner 验证单个目标, 返回结果 dict。

    若单包验证超过 timeout 秒未完成, 判定为超时: 清理 VM 残留进程,
    返回 overall=timeout 的占位结果, 由主流程记录并最后统一重试。
    """
    stem = target["file_stem"]
    b64 = _b64(target)
    print("\n[verify] === %s === (timeout=%ds)" % (stem, timeout))
    t0 = time.monotonic()
    exit_code, out = vm_exec.run_capture(
        "python3 %s %s" % (REMOTE_RUNNER, b64), deadline=timeout,
    )
    elapsed = round(time.monotonic() - t0, 1)
    is_timeout = exit_code == 124 or "[vm_exec] timed out" in out
    if is_timeout:
        print("[timeout] %s 超时 (%.1fs), 跳过, 稍后统一重试" % (stem, elapsed))
        _kill_stale_vm_procs()
        return {
            "name": target["name"],
            "file_stem": stem,
            "overall": "timeout",
            "error": "per-package timeout after %ss" % timeout,
            "elapsed": elapsed,
            "rpms": [], "install": None, "tests": [], "cleanup": None,
            "raw_output_tail": out[-1500:],
        }
    result = va._parse_result_block(out)
    if result is None:
        result = {
            "name": target["name"],
            "file_stem": stem,
            "overall": "error",
            "error": "no JSON block; ssh exit=%d" % exit_code,
            "raw_output_tail": out[-1500:],
        }
    result["file_stem"] = stem
    result["elapsed"] = elapsed
    print("[verify] %s -> overall=%s (%.1fs)" % (stem, result.get("overall"), elapsed))
    return result


# --------------------------------------------------------------------------
# 主流程
# --------------------------------------------------------------------------
def _parse_range_val(val):
    """解析 N:M 格式字符串, 返回 (start, end) 或 (None, None)。"""
    try:
        parts = val.split(":")
        if len(parts) == 2:
            s, e = int(parts[0]), int(parts[1])
            if s >= 1 and e >= s:
                return s, e
    except (ValueError, IndexError):
        pass
    print("[range] 警告: --range 格式应为 N:M (如 1:50), 忽略")
    return None, None


def parse_args(argv):
    only = []
    reuse_only = False
    force = False
    limit = 0
    range_start = None
    range_end = None
    new_run = False
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--reuse-only":
            reuse_only = True
        elif a == "--force":
            force = True
        elif a == "--new-run":
            new_run = True
        elif a == "--limit":
            i += 1
            if i < len(argv):
                try:
                    limit = int(argv[i])
                except ValueError:
                    limit = 0
        elif a.startswith("--limit="):
            try:
                limit = int(a.split("=", 1)[1])
            except ValueError:
                limit = 0
        elif a.startswith("--range="):
            range_start, range_end = _parse_range_val(a.split("=", 1)[1])
        elif a == "--range":
            i += 1
            if i < len(argv):
                range_start, range_end = _parse_range_val(argv[i])
        else:
            only.append(a)
        i += 1
    return set(only), reuse_only, force, limit, range_start, range_end, new_run


def _copy_data_files(src_dir):
    """从 src_dir 拷贝数据文件到当前 REPORTS_DIR, 返回拷贝数。"""
    if not os.path.isdir(src_dir):
        return 0
    import shutil
    n = 0
    for name in ("packages.json", "catalog.json"):
        s = os.path.join(src_dir, name)
        if os.path.isfile(s):
            shutil.copy2(s, os.path.join(REPORTS_DIR, name))
            n += 1
    return n


def apply_range(entries, range_start, range_end, pkg_data):
    """对 packages 清单按 name 排序后截取第 range_start 到 range_end 个 (1-indexed)。

    返回截取后的 entries 子集。
    range_start/range_end 为 None 时不截取, 原样返回。
    """
    if range_start is None or range_end is None:
        return entries
    sorted_pkgs = sorted(pkg_data.get("packages", []), key=lambda p: (p.get("name", ""), p.get("arch", "")))
    total = len(sorted_pkgs)
    s = max(range_start - 1, 0)
    e = min(range_end, total)
    sliced = sorted_pkgs[s:e]
    sliced_files = {p.get("file") for p in sliced}
    result = [entry for entry in entries if entry.get("file") in sliced_files]
    print("[range] 仓库清单按 name 排序后截取第 %d:%d (共 %d 个, 总 %d), 截取后 %d 个候选条目"
          % (range_start, range_end, e - s, total, len(result)))
    return result


def main():
    global REPORTS_DIR, PACKAGES_JSON, CATALOG_JSON, TIMED_OUT_FILE
    only, reuse_only, force, limit, range_start, range_end, new_run = parse_args(sys.argv[1:])
    if new_run:
        # 强制新建时间戳目录, 并把上一会话的数据文件拷贝过来
        prev = report_dir.previous_run_dir()
        REPORTS_DIR = report_dir.resolve(force_new=True)
        PACKAGES_JSON = os.path.join(REPORTS_DIR, "packages.json")
        CATALOG_JSON = os.path.join(REPORTS_DIR, "catalog.json")
        TIMED_OUT_FILE = os.path.join(REPORTS_DIR, "timed_out_stems.txt")
        va.REPORTS_DIR = REPORTS_DIR  # generate_report 页脚引用它
        copied = _copy_data_files(prev) if prev else 0
        print("[dir] 新建报告目录 %s" % REPORTS_DIR)
        if copied:
            print("[dir] 从上一会话 %s 拷贝 %d 个数据文件" % (prev, copied))
        else:
            print("[dir] 未找到上一会话数据文件, 请先运行 fetch_packages.py")
    os.makedirs(REPORTS_DIR, exist_ok=True)
    try:
        sys.stdout.reconfigure(line_buffering=True)
    except Exception:
        pass

    only, reuse_only, force, limit, range_start, range_end, _ = parse_args(sys.argv[1:])
    entries, pkg_data = load_all_entries()
    catalog_by_file, catalog_by_name = load_catalog_index()

    # --range 截取: 从 packages.json 的 range 字段或命令行 --range 读取
    # 命令行显式指定优先级更高
    if range_start is None and range_end is None:
        rng = pkg_data.get("range")
        if rng and isinstance(rng, dict):
            range_start = rng.get("start")
            range_end = rng.get("end")
    if range_start is not None and range_end is not None:
        entries = apply_range(entries, range_start, range_end, pkg_data)

    print("[plan] RPM 文件: %d" % len(entries))

    # 第一遍: 分类
    todo_vm = []
    n_done = 0
    n_reuse = 0
    n_src = 0
    n_skip_existing = 0
    env_info = None

    for entry in entries:
        filename = entry["file"]
        stem = file_stem(filename)
        if only and stem not in only:
            continue
        md_path = os.path.join(REPORTS_DIR, "report_%s.md" % stem)
        if os.path.exists(md_path) and not force:
            n_skip_existing += 1
            continue

        # .src.rpm: 本地跳过报告
        if filename.endswith(".src.rpm"):
            if env_info is None:
                env_info = _get_env_lazy()
            r = src_result(entry)
            _save(stem, generate_src_report(entry, env_info), r, env_info)
            n_src += 1
            continue

        # 复用: 已有 results_<包名>.json 且 rpms[0].file == filename
        pkg_name = entry.get("name") or parse_pkg_name(filename)
        reuse = find_reuse(filename, pkg_name)
        if reuse:
            r, env_info = reuse[0], reuse[1] or env_info or _get_env_lazy()
            r = dict(r)  # shallow copy, 不污染原
            r["file_stem"] = stem
            _save(stem, generate_report(r, env_info, stem), r, env_info)
            n_reuse += 1
            continue

        # 需要连接验证目标执行验证
        todo_vm.append(entry)

    print("[plan] 已存在跳过: %d | src.rpm 跳过报告: %d | 复用已有: %d | 待验证: %d"
          % (n_skip_existing, n_src, n_reuse, len(todo_vm)))

    if reuse_only:
        print("[done] --reuse-only 模式, 不执行目标验证")
        return 0

    if todo_vm:
        if not va.upload_assets():
            return 1
        if env_info is None:
            env_info = va.gather_env()
        print("[env] %s | kernel=%s | arch=%s | rpm=%s"
              % (env_info.get("pretty"), env_info.get("kernel"),
                 env_info.get("arch"), env_info.get("rpm_ver")))

    processed = 0
    timed_out = []   # [(stem, entry), ...]  超时包, 最后统一重试
    for entry in todo_vm:
        filename = entry["file"]
        stem = file_stem(filename)
        md_path = os.path.join(REPORTS_DIR, "report_%s.md" % stem)
        if os.path.exists(md_path) and not force:
            continue
        try:
            target = build_target(entry, catalog_by_file, catalog_by_name)
            result = verify_target(target)
        except Exception as e:
            result = {
                "name": entry.get("name", stem), "file_stem": stem,
                "overall": "error", "error": "orchestrator: %s" % e,
                "rpms": [], "install": None, "tests": [], "cleanup": None,
            }
            print("[error] %s 编排异常: %s" % (stem, e))

        if result.get("overall") == "timeout":
            # 超时: 不保存最终报告 (便于断点续传时重新验证),
            # 仅记录到列表 + 持久化文件, 最后统一重试
            timed_out.append((stem, entry))
            _append_timed_out(stem)
            processed += 1
            print("[done] %d 跳过(超时) %s, 将在最后重试" % (processed, stem))
        else:
            _save(stem, generate_report(result, env_info, stem), result, env_info)
            processed += 1
            print("[done] %d 已保存 report_%s.md (overall=%s)"
                  % (processed, stem, result.get("overall")))
        if limit and processed >= limit:
            print("[limit] 达到 --limit=%d, 停止" % limit)
            break

    # === 最后统一重试超时的包 (放宽超时到 RETRY_TIMEOUT) ===
    retry_ok = 0
    retry_fail = 0
    if timed_out:
        print("\n[retry] === 统一重试 %d 个超时包 (超时=%ds) ==="
              % (len(timed_out), RETRY_TIMEOUT))
        for idx, (stem, entry) in enumerate(timed_out, 1):
            print("[retry] (%d/%d) %s ..." % (idx, len(timed_out), stem))
            try:
                target = build_target(entry, catalog_by_file, catalog_by_name)
                result = verify_target(target, timeout=RETRY_TIMEOUT)
            except Exception as e:
                result = {
                    "name": entry.get("name", stem), "file_stem": stem,
                    "overall": "error", "error": "retry: %s" % e,
                    "rpms": [], "install": None, "tests": [], "cleanup": None,
                }
                print("[retry] %s 编排异常: %s" % (stem, e))
            _save(stem, generate_report(result, env_info, stem), result, env_info)
            if result.get("overall") == "timeout":
                retry_fail += 1
                print("[retry] %s 仍超时, 已保存 timeout 报告" % stem)
            else:
                retry_ok += 1
                print("[retry] %s 重试成功 (overall=%s)"
                      % (stem, result.get("overall")))
        print("[retry] 重试完成: 成功 %d, 仍超时 %d" % (retry_ok, retry_fail))

    print("\n[summary] 本次: 目标验证 %d (其中超时跳过 %d, 重试成功 %d, 仍超时 %d), "
          "复用 %d, src 跳过 %d, 已存在跳过 %d"
          % (processed, len(timed_out), retry_ok, retry_fail,
             n_reuse, n_src, n_skip_existing))
    return 0


def _load_env_from_existing():
    """从已有的 results_*.json 读一份 env (不连验证目标)。"""
    import glob
    for jp in sorted(glob.glob(os.path.join(REPORTS_DIR, "results_*.json"))):
        try:
            d = json.load(open(jp, encoding="utf-8"))
            env = d.get("env")
            if env and env.get("kernel") and env["kernel"] != "—":
                return env
        except Exception:
            continue
    return None


def _get_env_lazy():
    """懒加载环境信息: 优先读已有 results JSON; 否则连验证目标; 再否则用默认值。"""
    env = _load_env_from_existing()
    if env:
        return env
    try:
        if va.upload_assets():
            return va.gather_env()
    except Exception as e:
        print("[env] 警告: 获取环境信息失败 (%s), 用默认值" % e)
    return {"pretty": TARGET_OS["name"], "kernel": "—", "arch": "aarch64", "rpm_ver": "—",
            "mode": vm_config.mode(), "mode_label": vm_config.mode_label(),
            "target": vm_config.target_desc()}


def _save(stem, report_text, result, env_info):
    """立即落盘 report + results (完成一个存一个)。"""
    md_path = os.path.join(REPORTS_DIR, "report_%s.md" % stem)
    with open(md_path, "w", encoding="utf-8") as f:
        f.write(report_text)
    jp = os.path.join(REPORTS_DIR, "results_%s.json" % stem)
    with open(jp, "w", encoding="utf-8") as f:
        json.dump({"env": env_info or {}, "result": result}, f, ensure_ascii=False, indent=2)


def _append_timed_out(stem):
    """将超时的 stem 追加记录到持久化文件 (防中断丢失)。"""
    try:
        with open(TIMED_OUT_FILE, "a", encoding="utf-8") as f:
            f.write(stem + "\n")
    except Exception:
        pass


if __name__ == "__main__":
    sys.exit(main())
