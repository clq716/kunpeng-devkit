#!/usr/bin/env python3
"""本地 RPM 目录兼容性验证 (逐文件, 把本地 *.rpm 上传到验证目标后安装测试)。

与 verify_all.py / verify_all_files.py 的区别:
  - 它们从源仓库 (source.mirror_base) 下载 RPM;
  - 本脚本把本地目录 (source.local_dir / OE_LOCAL_DIR) 中的 *.rpm 文件
    直接 SCP 上传到验证目标, 再由 remote_runner 以 local_files 模式
    (跳过 curl 下载) 完成 dnf install + 功能测试, 逐文件出报告。

典型场景: 验证本地构建/拷贝/收集的 RPM 包能否在目标 OS 上安装并功能可用,
无需联网抓取仓库包列表。

验证目标 (vm_config.yaml 的 `mode` 或 OE_VM_MODE, 与其它编排器一致):
  local_vm : 本机 QEMU 虚拟机; remote : SSH 直连远端目标 OS 服务器。

报告命名: report_<file_stem>.md / results_<file_stem>.json
断点续传: report_<file_stem>.md 已存在则跳过 (--force 强制重做)
跳过规则: 复用 test_registry.should_skip (源码包/调试包/核心系统类库)

用法:
  python3 verify_local_dir.py                        # 验证本地目录全部 RPM
  python3 verify_local_dir.py atop-2.7.1-4.aarch64   # 只验证指定 file_stem/包名
  python3 verify_local_dir.py --force atop           # 强制重做指定包
  python3 verify_local_dir.py --limit 5              # 只验证前 5 个未完成包
  python3 verify_local_dir.py --range 1:50           # 截取本地清单第 1~50 个软件包再构建计划
  python3 verify_local_dir.py --range 50:100         # 截取本地清单第 50~100 个软件包再构建计划
  python3 verify_local_dir.py --new-run              # 新建时间戳报告目录
  OE_LOCAL_DIR=/path/to/rpms python3 verify_local_dir.py   # 覆盖本地目录

本地目录来源优先级: 环境变量 OE_LOCAL_DIR > vm_config.yaml 的 source.local_dir。
报告目录为时间戳目录 `reports_YYYYMMDD_HHMM/` (由本脚本新建/复用),
也可用 OE_REPORTS_DIR 显式覆盖; 汇总报告用 gen_summary.py 生成。
"""

import datetime
import json
import os
import re
import shlex
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import vm_exec
import vm_config  # vm_config.yaml 配置加载
import test_registry as reg
import report_dir  # 时间戳报告目录 (reports_YYYYMMDD_HHMM/)
import verify_all as va  # 复用 upload_assets / gather_env / verify_target / generate_report / generic_tests

# 报告目录: 默认复用当前会话时间戳目录; --new-run 强制新建。
REPORTS_DIR = report_dir.resolve()
PACKAGES_JSON = os.path.join(REPORTS_DIR, "packages.json")
CATALOG_JSON = os.path.join(REPORTS_DIR, "catalog.json")

MIRROR_BASE = vm_config.mirror_base()
SOURCE_OS = vm_config.source_os()
TARGET_OS = vm_config.target_os()
SOURCE_DESC = vm_config.source_desc()

# 验证目标上的本地 RPM 暂存目录 (编排器把本地 *.rpm 上传到这里)
LOCAL_STAGE_DIR = "/tmp/oe_verify_local"

QF = (
    "Name:%{NAME}\n"
    "Version:%{VERSION}\n"
    "Release:%{RELEASE}\n"
    "Arch:%{ARCH}\n"
    "Summary:%{SUMMARY}\n"
    "Vendor:%{VENDOR}\n"
    "License:%{LICENSE}\n"
    "Url:%{URL}\n"
    "Size:%{SIZE}\n"
    "SourceRpm:%{SOURCERPM}\n"
)


# --------------------------------------------------------------------------
# 本地 RPM 元数据抽取 (本机 rpm -qp, 无需联网)
# --------------------------------------------------------------------------
def _run(cmd, timeout=40):
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return p.returncode, p.stdout, p.stderr
    except subprocess.TimeoutExpired:
        return 124, "", "timeout"
    except Exception as e:
        return 1, "", str(e)


def local_rpm_meta(path):
    """用本机 rpm -qp 抽取本地 RPM 元数据 (name/version/requires/files 等)。"""
    rec = {}
    code, out, err = _run(["rpm", "-qp", "--qf", QF, path], timeout=40)
    if code == 0 and out.strip():
        for line in out.splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                rec[k.strip().lower()] = v.strip()
        rec["ok"] = True
    else:
        rec["ok"] = False
        rec["error"] = (err or out).strip()[-300:]
        return rec
    # requires (去重, 过滤 rpmlib/config 等)
    _, rq_out, _ = _run(["bash", "-c",
        "rpm -qpR --requires '%s' 2>/dev/null | grep -vE '^(rpmlib|config|rtld|libc\\.so|ld-linux|/ld-linux)' | awk '!seen[$0]++'" % path],
        timeout=40)
    rec["requires"] = [ln.strip() for ln in rq_out.splitlines() if ln.strip()]
    _, provides_out, _ = _run(["rpm", "-qp", "--provides", path], timeout=40)
    rec["provides"] = [ln.strip() for ln in provides_out.splitlines() if ln.strip()]
    # 文件清单 (供通用用例生成二进制可用性检查)
    _, fl_out, _ = _run(["rpm", "-qlp", path], timeout=40)
    rec["files"] = [ln.strip() for ln in fl_out.splitlines()
                     if ln.strip() and not ln.startswith("(contains no files)")][:500]
    _, sz_out, _ = _run(["bash", "-c", "ls -lh '%s' | awk '{print $5}'" % path], timeout=10)
    rec["size_human"] = sz_out.strip()
    return rec


# --------------------------------------------------------------------------
# 扫描本地目录 + 构建计划
# --------------------------------------------------------------------------
def scan_local_dir(local_dir):
    """递归扫描本地目录, 返回全部 *.rpm 文件的绝对路径 (排序)。"""
    found = []
    for root, _dirs, names in os.walk(local_dir):
        for n in sorted(names):
            if n.endswith(".rpm"):
                found.append(os.path.join(root, n))
    found.sort()
    return found


def parse_pkg_name(filename):
    """从 RPM 文件名近似解析包名 (去 版本-release.arch.rpm)。"""
    m = re.match(r"^(.+?)-[0-9].*?\\.(aarch64|noarch|x86_64)\\.rpm$", filename)
    return m.group(1) if m else filename


def build_plan(local_rpms):
    """根据本地 RPM 列表构建待验证计划与跳过清单。

    返回 (plan, skipped):
      plan:   [{name, file_stem, key, rpms, pkg_names, local_files, meta,
                compat_deps, category, description}]
      skipped: [{name, file, reason, category}]
    跳过规则复用 test_registry.should_skip (源码包/调试包/核心系统类库)。
    """
    plan = []
    skipped = []
    stem_used = {}
    for path in local_rpms:
        fname = os.path.basename(path)
        meta = local_rpm_meta(path)
        name = meta.get("name") or parse_pkg_name(fname)
        skip, reason = reg.should_skip(name, fname)
        if skip:
            skipped.append({"name": name, "file": fname, "reason": reason,
                            "category": reason, "path": path})
            continue
        # 报告文件名: file_stem, 同名冲突时追加 _N 后缀
        stem = re.sub(r"\.rpm$", "", fname)
        if stem in stem_used:
            stem_used[stem] += 1
            stem = "%s_%d" % (stem, stem_used[stem])
        else:
            stem_used[stem] = 1
        compat_deps = reg.get_compat_install_pkgs(meta.get("requires") or [])
        plan.append({
            "name": name,
            "file_stem": stem,
            "key": stem,
            "rpms": [fname],
            "pkg_names": [name],
            "local_files": [path],
            "meta": meta,
            "compat_deps": compat_deps,
            "category": "",
            "description": meta.get("summary", "") or "",
        })
    plan.sort(key=lambda t: t["file_stem"])
    skipped.sort(key=lambda s: s["name"])
    return plan, skipped


def capability_name(value):
    """从 RPM capability 中去掉版本约束，保留 soname 等 capability 后缀。"""
    name = re.sub(r"\s*(<=|>=|<|>|=|==)\s.*$", "", value).strip()
    return re.sub(r"\(aarch-64\)", "", name).strip()


def detect_plan_dependencies(plan):
    """依据包名及 RPM Provides 检测本地计划内包间依赖。"""
    by_name = {}
    providers = {}
    for item in plan:
        by_name.setdefault(item["name"], []).append(item)
        capabilities = set(item["meta"].get("provides") or [])
        capabilities.add(item["name"])
        for capability in capabilities:
            providers.setdefault(capability_name(capability), []).append(item)

    deps_map = {}
    for item in plan:
        deps = set()
        for req in item["meta"].get("requires") or []:
            req_name = capability_name(req)
            if req_name == item["name"]:
                continue
            candidates = by_name.get(req_name, []) + providers.get(req_name, [])
            candidates = [candidate for candidate in candidates if candidate["key"] != item["key"]]
            if candidates:
                # 同 capability 有多个本地提供者时使用稳定的文件名顺序。
                candidates.sort(key=lambda candidate: candidate["file_stem"])
                deps.add(candidates[0]["key"])
        if deps:
            deps_map[item["key"]] = sorted(deps)
    return deps_map


def topo_sort_plan(plan, deps_map):
    """按计划内依赖拓扑排序；依赖先验证并安装，依赖方后验证。"""
    by_key = {item["key"]: item for item in plan}
    state = {}
    result = []

    def visit(key, path):
        if state.get(key) == 2:
            return
        if key in path:
            print("[plan] 警告: 检测到依赖环，保留稳定排序: %s" % " -> ".join(path + [key]))
            return
        path.append(key)
        for dep_key in deps_map.get(key, []):
            if dep_key in by_key:
                visit(dep_key, path)
        path.pop()
        if state.get(key) != 2:
            state[key] = 2
            result.append(by_key[key])

    for item in plan:
        visit(item["key"], [])
    return result


def expand_with_dependencies(selected, deps_map):
    """将选择的计划项扩展为包含其所有计划内传递依赖。"""
    expanded = set()

    def add(key):
        if key in expanded:
            return
        expanded.add(key)
        for dep_key in deps_map.get(key, []):
            add(dep_key)

    for item in selected:
        add(item["key"])
    return expanded


def exact_pinned_dependency_keys(item, deps_map, by_key):
    """返回 item 的计划内精确版本依赖闭包，依赖顺序在前。"""
    name_to_keys = {}
    for key, candidate in by_key.items():
        name_to_keys.setdefault(candidate["name"], []).append(key)

    def pinned_deps(key):
        current = by_key[key]
        result = set()
        for req in current["meta"].get("requires") or []:
            if not re.search(r"\s(=|==)\s", req):
                continue
            req_name = capability_name(req)
            candidates = name_to_keys.get(req_name, [])
            if not candidates:
                candidates = [
                    dep_key for dep_key in deps_map.get(key, [])
                    if req_name in {
                        capability_name(value)
                        for value in (by_key.get(dep_key, {}).get("meta", {}).get("provides") or [])
                    }
                ]
            result.update(candidates)
        return result.intersection(deps_map.get(key, []))

    ordered = []
    seen = set()

    def visit(key):
        if key in seen:
            return
        seen.add(key)
        for dep_key in sorted(pinned_deps(key)):
            visit(dep_key)
        if key != item["key"]:
            ordered.append(by_key[key])

    visit(item["key"])
    return ordered


# --------------------------------------------------------------------------
# 目标定义构造
# --------------------------------------------------------------------------
# （本地 RPM 文件上传与依赖预装均复用该缓存，避免重复传输）
_uploaded_files = {}


def upload_local_rpm_cached(item):
    key = item["key"]
    if key not in _uploaded_files:
        local_path = item["local_files"][0]
        print("[upload] %s -> %s" % (os.path.basename(local_path), LOCAL_STAGE_DIR))
        _uploaded_files[key] = upload_local_rpm(local_path)
    return _uploaded_files[key]


def rpm_nevra(item):
    meta = item["meta"]
    if not all(meta.get(k) for k in ("name", "version", "release", "arch")):
        return ""
    return "%s-%s-%s.%s" % (meta["name"], meta["version"], meta["release"], meta["arch"])


def ensure_local_dependency_installed(item, remote_path):
    """确保计划内已通过验证的本地依赖精确 NEVRA 已安装在验证目标上。"""
    nevra = rpm_nevra(item)
    if not nevra:
        return False, "RPM 元数据缺少 NEVRA，无法确认依赖安装状态"
    quoted_nevra = shlex.quote(nevra)
    code, out = vm_exec.run_capture("rpm -q %s >/dev/null 2>&1" % quoted_nevra, deadline=30)
    if code == 0:
        return True, "already installed: %s" % nevra
    cmd = "[ -f /etc/profile ] && . /etc/profile >/dev/null 2>&1; dnf install -y %s" % shlex.quote(remote_path)
    code, out = vm_exec.run_capture(cmd, deadline=600)
    check_code, check_out = vm_exec.run_capture("rpm -q %s 2>&1" % quoted_nevra, deadline=30)
    if check_code == 0:
        return True, out
    return False, out or check_out


# --------------------------------------------------------------------------
# 数据落盘 (供 remote_runner local_files 模式)
# --------------------------------------------------------------------------
def build_target(item, remote_files):
    """把计划项构造成 remote_runner 目标定义。

    remote_files: 本地 RPM 上传到验证目标后的绝对路径列表, 与 item["local_files"]
    一一对应。remote_runner 据此跳过 curl 下载, 直接安装本地文件。
    """
    meta = item["meta"]
    name = item["name"]
    spec = reg.SPECIFIC.get(name)
    if spec:
        tests = spec["tests"]
        category = spec.get("category", "")
        description = spec.get("description", "")
    else:
        real_name = meta.get("name") or name
        tests = va.generic_tests(real_name, meta)
        category = ""
        description = meta.get("summary", "") or ""
    return {
        "name": name,
        "category": category,
        "description": description,
        "mirror_base": MIRROR_BASE,
        "rpms": item["rpms"],
        "pkg_names": item["pkg_names"],
        "local_files": remote_files,
        "tests": tests,
        "compat_deps": item["compat_deps"],
    }


# --------------------------------------------------------------------------
# 上传本地 RPM 到验证目标
# --------------------------------------------------------------------------
def upload_local_rpm(local_path):
    """上传单个本地 RPM 到验证目标暂存目录, 返回远端绝对路径。"""
    vm_exec.run_capture("mkdir -p %s" % LOCAL_STAGE_DIR, deadline=30)
    remote = LOCAL_STAGE_DIR + "/" + os.path.basename(local_path)
    vm_exec.scp_put(local_path, remote)
    return remote


# --------------------------------------------------------------------------
# 数据落盘 (packages.json / catalog.json)
# --------------------------------------------------------------------------
def write_data_files(plan, skipped):
    packages = []
    for item in plan:
        packages.append({
            "name": item["name"],
            "version": item["meta"].get("version", ""),
            "release": item["meta"].get("release", ""),
            "arch": item["meta"].get("arch", ""),
            "file": item["rpms"][0],
            "local_path": item["local_files"][0],
            "skip": False,
            "skip_reason": "",
        })
    for s in skipped:
        packages.append({
            "name": s["name"],
            "file": s["file"],
            "local_path": s.get("path"),
            "skip": True,
            "skip_reason": s["reason"],
        })
    out = {
        "mode": "local_dir",
        "local_dir": LOCAL_DIR,
        "mirror_base": MIRROR_BASE,
        "source_desc": SOURCE_DESC,
        "fetched_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "total_files": len(packages),
        "to_test": len(plan),
        "packages": packages,
    }
    with open(PACKAGES_JSON, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)
    # catalog.json: 与仓库模式一致的元数据目录 (供后续工具复用)
    catalog = [dict(item["meta"], file=item["rpms"][0]) for item in plan]
    with open(CATALOG_JSON, "w", encoding="utf-8") as f:
        json.dump(catalog, f, ensure_ascii=False, indent=2)
    print("[data] 已写出 %s" % PACKAGES_JSON)
    print("[data] 已写出 %s" % CATALOG_JSON)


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
    force = False
    limit = 0
    range_start = None
    range_end = None
    new_run = False
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--force":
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
    return set(only), force, limit, range_start, range_end, new_run


def main():
    global REPORTS_DIR, PACKAGES_JSON, CATALOG_JSON, LOCAL_DIR
    only, force, limit, range_start, range_end, new_run = parse_args(sys.argv[1:])

    if new_run:
        REPORTS_DIR = report_dir.resolve(force_new=True)
        PACKAGES_JSON = os.path.join(REPORTS_DIR, "packages.json")
        CATALOG_JSON = os.path.join(REPORTS_DIR, "catalog.json")
        va.REPORTS_DIR = REPORTS_DIR  # generate_report 页脚引用它
        print("[dir] 新建报告目录 %s" % REPORTS_DIR)
    os.makedirs(REPORTS_DIR, exist_ok=True)
    try:
        sys.stdout.reconfigure(line_buffering=True)
    except Exception:
        pass

    LOCAL_DIR = vm_config.local_dir()
    if not LOCAL_DIR:
        print("[error] 未配置本地 RPM 目录: 请设置环境变量 OE_LOCAL_DIR 或 "
              "vm_config.yaml 的 source.local_dir")
        return 1
    LOCAL_DIR = os.path.abspath(os.path.expanduser(LOCAL_DIR))
    if not os.path.isdir(LOCAL_DIR):
        print("[error] 本地 RPM 目录不存在: %s" % LOCAL_DIR)
        return 1

    local_rpms = scan_local_dir(LOCAL_DIR)
    print("[scan] 本地目录 %s 共发现 %d 个 .rpm 文件" % (LOCAL_DIR, len(local_rpms)))
    if not local_rpms:
        print("[error] 本地目录中没有 .rpm 文件, 终止。")
        return 1

    # 对完整目录构建依赖图，之后再应用 --range / only，以便将范围外的
    # 计划内依赖补入验证计划，避免依赖方先于依赖执行或因依赖未被选中而失败。
    full_plan, skipped = build_plan(local_rpms)
    deps_map = detect_plan_dependencies(full_plan)
    by_key = {item["key"]: item for item in full_plan}
    write_data_files(full_plan, skipped)

    plan = full_plan
    if range_start is not None and range_end is not None:
        s = max(range_start - 1, 0)
        e = min(range_end, len(local_rpms))
        selected_paths = set(local_rpms[s:e])
        ranged = [item for item in full_plan if item["local_files"][0] in selected_paths]
        expanded_keys = expand_with_dependencies(ranged, deps_map)
        plan = [item for item in full_plan if item["key"] in expanded_keys]
        print("[range] 选择 %d 个文件；补入依赖后计划 %d 个包" % (len(ranged), len(plan)))

    # only 过滤: 匹配 file_stem / 包名 / 完整文件名；自动带入完整目录中的计划内依赖
    if only:
        selected = [t for t in plan
                    if t["file_stem"] in only or t["name"] in only
                    or t["rpms"][0] in only]
        if not selected:
            print("[plan] 警告: 未匹配到指定包")
        expanded_keys = expand_with_dependencies(selected, deps_map)
        plan = [item for item in full_plan if item["key"] in expanded_keys]

    plan = topo_sort_plan(plan, deps_map)

    skip_counts = {}
    for s in skipped:
        skip_counts[s["reason"]] = skip_counts.get(s["reason"], 0) + 1
    print("[plan] 待验证 %d 个, 跳过 %d 个:" % (len(plan), len(skipped)))
    for reason, cnt in sorted(skip_counts.items(), key=lambda x: -x[1]):
        print("[plan]   - %d 个: %s" % (cnt, reason))
    dep_count = sum(1 for t in plan if deps_map.get(t["key"]))
    if dep_count:
        print("[plan] 检测到 %d 个包存在本地目录内依赖，已按拓扑序排列" % dep_count)
        for t in plan:
            deps = [by_key[key]["name"] for key in deps_map.get(t["key"], []) if key in by_key]
            if deps:
                print("[plan]   %s -> 依赖: %s" % (t["name"], ", ".join(deps)))
    for t in plan:
        if t["compat_deps"]:
            print("[compat] %s: 检测到核心系统类库依赖, 将预装目标 OS 系统库: %s"
                  % (t["name"], ", ".join(t["compat_deps"])))

    if not plan:
        print("[done] 没有可验证的包, 终止。")
        return 0

    if not va.upload_assets():
        return 1
    env_info = va.gather_env()
    print("[env] %s | kernel=%s | arch=%s | rpm=%s | 包来源: %s"
          % (env_info.get("pretty"), env_info.get("kernel"),
             env_info.get("arch"), env_info.get("rpm_ver"), SOURCE_DESC))

    processed = 0
    skipped_done = 0
    verified_results = {}
    for item in plan:
        stem = item["file_stem"]
        md_path = os.path.join(REPORTS_DIR, "report_%s.md" % stem)
        json_path = os.path.join(REPORTS_DIR, "results_%s.json" % stem)
        if os.path.exists(md_path) and not (force and (not only or item["name"] in only or stem in only or item["rpms"][0] in only)):
            print("[skip] %s 已有报告, 跳过" % stem)
            skipped_done += 1
            try:
                with open(json_path, encoding="utf-8") as f:
                    old_result = json.load(f).get("result")
                if old_result:
                    verified_results[item["key"]] = old_result
            except (OSError, ValueError, AttributeError):
                pass
            continue

        # 先保证精确版本锁定的计划内依赖已在目标机，处理断点续传时报告存在
        # 但依赖可能已被清理/重建目标的情况。
        preinstalled = []
        for dep_item in exact_pinned_dependency_keys(item, deps_map, by_key):
            dep_result = verified_results.get(dep_item["key"])
            dep_install = (dep_result or {}).get("install") or {}
            dep_usable = (dep_result or {}).get("overall") == "pass" or dep_install.get("installed") is True
            if not dep_usable:
                continue
            dep_remote = upload_local_rpm_cached(dep_item)
            ok, dep_output = ensure_local_dependency_installed(dep_item, dep_remote)
            preinstalled.append({"name": dep_item["name"], "nevra": rpm_nevra(dep_item),
                                 "installed": ok, "output": dep_output[-1000:]})
            if ok:
                print("[dep] 已确保依赖 %s (%s) 安装" % (dep_item["name"], rpm_nevra(dep_item)))
            else:
                print("[dep] 警告: 依赖 %s 预装失败，继续验证 %s" % (dep_item["name"], item["name"]))

        # 上传本地 RPM 到验证目标 (逐文件)
        remote_rpm = upload_local_rpm_cached(item)
        # 构造目标定义并验证 (local_files 模式, remote_runner 跳过 curl 下载)
        try:
            target = build_target(item, [remote_rpm])
            result = va.verify_target(target)
        except Exception as e:
            result = {"name": item["name"], "file_stem": stem,
                      "overall": "error", "error": "orchestrator: %s" % e,
                      "rpms": [], "install": None, "tests": [], "cleanup": None}
            print("[error] %s 编排异常: %s" % (stem, e))
        result["file_stem"] = stem
        result["key"] = stem
        if preinstalled:
            result["preinstalled_deps"] = preinstalled
        # 立即落盘 (完成一个存一个)
        report_text = va.generate_report(result, env_info)
        with open(md_path, "w", encoding="utf-8") as f:
            f.write(report_text)
        with open(json_path, "w", encoding="utf-8") as f:
            json.dump({"env": env_info, "result": result}, f, ensure_ascii=False, indent=2)
        verified_results[item["key"]] = result
        processed += 1
        print("[done] %d 已保存 %s (overall=%s)"
              % (processed, md_path, result.get("overall")))
        if limit and processed >= limit:
            print("[limit] 达到 --limit=%d, 停止" % limit)
            break

    print("\n[summary] 本地目录验证完成: 本次处理 %d, 跳过已完成 %d"
          % (processed, skipped_done))
    print("[summary] 汇总报告请运行: python3 scripts/gen_summary.py")
    return 0


if __name__ == "__main__":
    sys.exit(main())
