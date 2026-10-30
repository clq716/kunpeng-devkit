#!/usr/bin/env python3
"""RPM 包跨版本兼容性验证 (本地编排器, 逐包出报告)。

基于已整理好的数据 (无需重新抓取/整理):
  - <报告目录>/packages.json : 待测清单 (去重到每个 (name, arch) 最新版, 含跳过标注)
  - <报告目录>/catalog.json  : 每个 RPM 的元数据 + 文件清单 (供通用用例生成)
  - scripts/test_registry.py: 手写用例 (SPECIFIC) + 多包分组 (GROUPS) + 跳过规则
  - assets/vm_config.yaml: 验证方式 + 源/目标 OS 定义 + 镜像源 URL

报告目录为时间戳目录 `reports_YYYYMMDD_HHMM/` (精确到分), 由 fetch_packages
新建, 本脚本默认复用该目录; `--new-run` 强制新建目录并从上一时间戳目录拷贝
数据文件 (packages.json/catalog.json)。也可用 OE_REPORTS_DIR 显式覆盖。

验证目标 (vm_config.yaml 的 `mode` 字段或 `OE_VM_MODE` 环境变量, 二选一):
  local_vm : 本机 QEMU 虚拟机 (用 vm_ctl.py 启动/管理)
  remote   : SSH 直连一台已装好目标 OS 的远端服务器 (默认, 无需本机 VM,
             ssh 段/OE_VM_* 填服务器连接信息)

对每个组件 (组主名或单包):
  1. 检查 <报告目录>/report_<name>.md 是否已存在 -> 已完成则跳过 (断点续传);
  2. 构造目标定义: SPECIFIC 用手写用例, 否则按 catalog 文件清单生成通用用例;
  3. 在验证目标上执行 下载 -> dnf install -> 功能测试 (成功安装的包保留, 不卸载);
  4. 立即写出 report_<name>.md 与 results_<name>.json (完成一个存一个)。

用法:
  python3 verify_all.py                       # 验证全部待测包 (跳过已完成)
  python3 verify_all.py atop gflags           # 只处理指定包 (默认仍跳过已完成)
  python3 verify_all.py --force atop         # 强制重做 (忽略已完成)
  python3 verify_all.py --limit 5            # 只处理前 5 个未完成包
  python3 verify_all.py --range 1:50         # 截取仓库清单第 1~50 个软件包再构建计划
  python3 verify_all.py --range 50:100       # 截取仓库清单第 50~100 个软件包再构建计划
  python3 verify_all.py --new-run            # 新建时间戳目录并拷贝上一会话数据文件
  OE_VM_MODE=remote OE_VM_HOST=10.0.0.8 OE_VM_PASS=xxx python3 verify_all.py
                                              # 切到远端服务器验证并覆盖连接信息

--range N:M 说明:
  全量读取 packages.json, 但只取第 N 到第 M 个软件包 (按 name 排序,
  1-indexed, 含两端) 作为候选, 再经过跳过规则和依赖拓扑排序构建计划。
  最终计划中包的个数可能超过 M-N+1 (因分组展开/依赖加入), 这是正常的。
  --range 也可从 packages.json 的 range 字段自动读取 (由 fetch_packages.py
  --range 写入), 命令行显式指定优先级更高。
"""

import base64
import datetime
import glob
import json
import os
import re
import shlex
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import vm_exec  # 本地 SSH/SCP 辅助
import vm_config  # vm_config.yaml 配置加载
import test_registry as reg  # SPECIFIC / GROUPS / 跳过规则
import report_dir  # 时间戳报告目录 (reports_YYYYMMDD_HHMM/)

# 报告目录: 默认复用当前会话时间戳目录 (fetch_packages 新建的那个);
# --new-run 强制新建目录并把上一会话的数据文件拷贝过来。
REPORTS_DIR = report_dir.resolve()
PACKAGES_JSON = os.path.join(REPORTS_DIR, "packages.json")
CATALOG_JSON = os.path.join(REPORTS_DIR, "catalog.json")

REMOTE_RUNNER = "/tmp/oe_remote_runner.py"
REMOTE_ASSET_DIR = "/tmp/oe_verify_assets"

MIRROR_BASE = vm_config.mirror_base()
SOURCE_OS = vm_config.source_os()
TARGET_OS = vm_config.target_os()
SOURCE_DESC = vm_config.source_desc()  # RPM 来源描述 (本地目录 / 源仓库 URL)


# --------------------------------------------------------------------------
# 数据加载
# --------------------------------------------------------------------------
def load_packages():
    """读取 packages.json, 返回 (to_test_list, all_list, data)。

    跳过逻辑统一由 build_plan 中的 should_skip() 决定:
    源码包(.src.rpm)/调试包(debuginfo)/核心系统类库包均跳过, 不纳入验证计划。
    跳过的包会在汇总报告 (gen_summary.py) 中列出并标注原因。
    """
    with open(PACKAGES_JSON, "r", encoding="utf-8") as f:
        data = json.load(f)
    all_pkgs = data.get("packages", [])
    to_test = all_pkgs  # 跳过逻辑由 build_plan 统一判定
    return to_test, all_pkgs, data


def load_catalog_index():
    """读取 catalog.json, 按 file 名建索引 (best-effort, 缺失返回 {})。

    同时从 results_*.json 中提取 RPM 元数据补充缺失的 requires 信息,
    以支持 catalog.json 不完整时的包间依赖检测。
    """
    idx = {}
    if os.path.exists(CATALOG_JSON):
        try:
            with open(CATALOG_JSON, "r", encoding="utf-8") as f:
                for e in json.load(f):
                    if e.get("file"):
                        idx[e["file"]] = e
        except Exception as e:
            print("[plan] 警告: 读取 catalog.json 失败 (%s)" % e)

    # 从 results_*.json 补充缺失的元数据 (尤其是 requires)
    supplemented = 0
    for rf in sorted(glob.glob(os.path.join(REPORTS_DIR, "results_*.json"))):
        try:
            d = json.load(open(rf, encoding="utf-8"))
            r = d.get("result", {})
            for rpm_entry in r.get("rpms", []):
                meta = rpm_entry.get("meta")
                fname = rpm_entry.get("file")
                if not meta or not fname:
                    continue
                existing = idx.get(fname)
                if not existing or not existing.get("requires"):
                    if meta.get("requires"):
                        idx[fname] = meta
                        supplemented += 1
        except Exception:
            pass
    if supplemented:
        print("[plan] 从 results_*.json 补充了 %d 个 RPM 的元数据" % supplemented)

    if not idx:
        print("[plan] 警告: catalog.json 不存在且无 results 数据, 通用用例将退化为最小集")
    return idx


def find_pkg_file(all_pkgs, name):
    """按包名查 packages.json 取其 RPM 文件名 (取最新/首个)。"""
    hit = None
    for p in all_pkgs:
        if p.get("name") == name and p.get("file"):
            hit = p
            break
    return (hit or {}).get("file")


# --------------------------------------------------------------------------
# 计划构建
# --------------------------------------------------------------------------
def build_plan(to_test, all_pkgs, catalog_idx=None):
    """返回待执行目标列表 [{name, rpms, pkg_names}]。

    遍历 to_test (按 name 排序):
      - 若 name 是某组非主成员 -> 跳过 (由组主名统一处理);
      - 若 name 是组主名 -> 整组 (各成员 RPM 一起安装/测试);
      - 否则单包。

    跳过处理 (跳过的包不纳入验证计划, 在汇总报告中列出原因):
      - should_skip(): 源码包(.src.rpm)/调试包(debuginfo)/核心系统类库包本身 均跳过;
      - detect_core_deps(): 检测包是否依赖核心系统类库低版本 (如 python(abi)=3.9,
        libperl.so.5.34 等)。不跳过 — 目标 OS 高版本系统库可能满足要求
        (如 GLIBCXX 符号向下兼容), 实际兼容性由 dnf install 在 VM 上验证。
    """
    ordered = sorted(to_test, key=lambda p: p["name"])
    plan = []
    skip_counts = {}    # 跳过原因分类统计
    core_dep_note = 0   # 依赖了核心类库低版本 (不跳过, 仅提示)
    for p in ordered:
        name = p["name"]
        if reg.covered_by_group(name):
            continue  # 组成员, 由组主名处理

        # should_skip: 源码包/调试包/核心系统类库包本身 均跳过
        skip, reason = reg.should_skip(name, p.get("file", ""))
        if skip:
            skip_counts[reason] = skip_counts.get(reason, 0) + 1
            print("[skip] %s: %s" % (name, reason))
            continue

        members = reg.group_members(name)
        if members:
            rpms, pkg_names = [], []
            group_files = {}  # member_name -> rpm_file
            for m in members:
                mf = find_pkg_file(all_pkgs, m)
                if mf:
                    rpms.append(mf)
                    pkg_names.append(m)
                    group_files[m] = mf
                else:
                    print("[plan] 警告: 组 %s 成员 %s 在 packages.json 中未找到 RPM" % (name, m))
            if not rpms:  # 组成员全缺失, 退化为单包
                rpms = [p["file"]]
                pkg_names = [name]
                group_files = {name: p["file"]}

            # 检测组内成员是否依赖核心系统类库低版本 (不跳过, 仅提示)
            if catalog_idx:
                for m, mf in group_files.items():
                    meta = catalog_idx.get(mf, {})
                    requires = meta.get("requires") or []
                    core_deps = reg.detect_core_deps(requires)
                    if core_deps:
                        core_dep_note += 1
                        deps_str = ", ".join(d[1] for d in core_deps[:3])
                        print("[note] %s (组 %s 成员): 依赖核心系统类库低版本 (%s), "
                              "将预装目标 OS 高版本系统库后验证" % (m, name, deps_str))
                        break  # 每组只提示一次

            key = p["file"].replace(".rpm", "")
            plan.append({"name": name, "key": key, "rpms": rpms, "pkg_names": pkg_names})
        else:
            # 检测是否依赖核心系统类库低版本 (不跳过, 仅提示)
            if catalog_idx:
                meta = catalog_idx.get(p.get("file", ""), {})
                requires = meta.get("requires") or []
                core_deps = reg.detect_core_deps(requires)
                if core_deps:
                    core_dep_note += 1
                    deps_str = ", ".join(d[1] for d in core_deps[:3])
                    print("[note] %s: 依赖核心系统类库低版本 (%s), "
                              "将预装目标 OS 高版本系统库后验证" % (name, deps_str))

            key = p["file"].replace(".rpm", "")
            plan.append({"name": name, "key": key, "rpms": [p["file"]], "pkg_names": [name]})

    if skip_counts:
        skip_total = sum(skip_counts.values())
        print("[plan] 跳过 %d 个包:" % skip_total)
        for reason, cnt in sorted(skip_counts.items(), key=lambda x: -x[1]):
            print("[plan]   - %d 个: %s" % (cnt, reason))
    if core_dep_note:
        print("[plan] 检测到 %d 个包依赖核心类库低版本 "
              "(不跳过, 将预装目标 OS 高版本系统库后验证, 均用 dnf 安装)"
              % core_dep_note)
    return plan


# --------------------------------------------------------------------------
# 包间依赖检测与拓扑排序
# --------------------------------------------------------------------------
def extract_req_name(req):
    """从依赖字符串中提取基础包名。

    例:
      'libXfont(aarch-64) = 1.5.4-12' -> 'libXfont'
      'libcroco = 0.6.13-3' -> 'libcroco'
      'libisl.so.15()(64bit)' -> 'libisl.so.15()(64bit)' (不会匹配包名)
    """
    name = re.sub(r'\(aarch-64\)', '', req).strip()
    name = re.sub(r'\s*(<=|>=|<|>|=|==)\s.*$', '', name).strip()
    return name


def detect_plan_dependencies(plan, catalog_idx):
    """检测计划内包之间的依赖关系。

    遍历每个计划项的 RPM requires, 若依赖名匹配另一个计划项名, 则记录依赖。
    返回: {item_name: [dep_name, ...]}
    """
    name_set = {item["name"] for item in plan}
    deps_map = {}
    for item in plan:
        name = item["name"]
        deps = set()
        for rpm_file in item["rpms"]:
            meta = catalog_idx.get(rpm_file, {})
            for req in meta.get("requires", []):
                req_name = extract_req_name(req)
                if req_name in name_set and req_name != name:
                    deps.add(req_name)
        if deps:
            deps_map[name] = sorted(deps)
    return deps_map


def topo_sort_plan(plan, deps_map):
    """拓扑排序: 被依赖的包排在前面, 依赖方排在后面。

    支持同包名多版本: 每个版本有唯一 key, visited 按 key 去重。
    """
    name_to_items = {}
    for item in plan:
        name_to_items.setdefault(item["name"], []).append(item)
    visited = set()  # 按 key 去重, 支持同包名多版本

    result = []

    def visit(name, path):
        if name in path:
            return  # 环, 跳过
        path.add(name)
        for dep in deps_map.get(name, []):
            if dep in name_to_items:
                visit(dep, path)
        path.discard(name)
        for item in name_to_items.get(name, []):
            key = item.get("key", item["name"])
            if key not in visited:
                visited.add(key)
                result.append(item)

    for item in plan:
        visit(item["name"], set())
    return result


def expand_only_with_deps(only, full_plan, deps_map):
    """将 only 集合扩展为包含其计划内依赖 (递归)。

    当用户指定只验证某些包时, 自动将其依赖的包也纳入计划,
    以便先验证依赖、安装后再验证下游包。
    """
    name_set = {item["name"] for item in full_plan}
    expanded = set()

    def add_with_deps(name):
        if name in expanded or name not in name_set:
            return
        expanded.add(name)
        for dep in deps_map.get(name, []):
            add_with_deps(dep)

    for name in only:
        add_with_deps(name)
    return expanded


def load_existing_result(key):
    """从已存在的 results_<key>.json 加载验证结果 (用于依赖安装判断)。"""
    json_path = os.path.join(REPORTS_DIR, "results_%s.json" % key)
    if not os.path.exists(json_path):
        return None
    try:
        d = json.load(open(json_path, encoding="utf-8"))
        return d.get("result")
    except Exception:
        return None


# --------------------------------------------------------------------------
# 依赖包安装 (在 VM 上, 安装后保留不卸载)
# --------------------------------------------------------------------------
def transitive_deps(name, deps_map, name_to_item, catalog_idx):
    """计算 name 的计划内依赖传递闭包 (含 name 自身), 按拓扑序返回 [target, ...]。

    install_dep_on_vm 只安装直接依赖时, dnf 无法解析传递依赖 (如 B 依赖 A,
    而 A 又依赖 P; 当 P 不在命令行时, dnf 只能从目标 OS 仓库找 P, 往往无匹配
    的源版本, 导致 A 也装不上)。这里把全部计划内依赖 (含传递) 一起装入
    单次 dnf 事务, 让 dnf 在命令行 RPM 之间互相解析跨包依赖。
    """
    ordered = []
    seen = set()

    def visit(n):
        if n in seen:
            return
        seen.add(n)
        for dep in deps_map.get(n, []):
            visit(dep)
        item = name_to_item.get(n)
        if item:
            ordered.append(item)

    visit(name)
    return ordered


def exact_pinned_closure(name, deps_map, name_to_item, catalog_idx):
    """计算 name 的「精确版本锁定」依赖传递闭包 (含 name 自身), 拓扑序返回。

    与 transitive_deps 的区别: 只在依赖边为「精确版本锁定 (=/==)」时继续下钻。
    只有被下游包精确锁定版本的源版本依赖才必须预装 20.03 RPM (目标 OS 原生包
    无法满足精确版本, 如 `ImageMagick = 1:6.9.10.67-6.oe1`); 无版本约束或
    `>=` 约束的依赖 (如 glib2、shadow、dbus、libX11) 由目标 OS 原生包即满足,
    若预装 20.03 RPM 反而会降级原生包并污染后续验证, 故不进入闭包。

    例如 NetworkManager-wwan -> NetworkManager(=) -> NetworkManager-libnm(=),
    链路全程精确锁定, 三个 20.03 RPM 一起预装, dnf 在命令行内互相解析;
    而 dbus-daemon -> shadow(无版本约束) 不进入闭包, 由原生 shadow-4.9 满足。
    """
    def pinned_plan_deps(n):
        """返回 n 的 requires 中精确锁定 (=/==) 的计划内依赖名集合。"""
        item = name_to_item.get(n)
        if not item:
            return set()
        pinned = set()
        reqs = []
        for rpm_file in item.get("rpms", []):
            meta = catalog_idx.get(rpm_file, {})
            reqs.extend(meta.get("requires") or [])
        for req in reqs:
            if re.search(r"\s(=|==)\s", req):
                pinned.add(extract_req_name(req))
        # 只保留确实是计划内包名的
        return {d for d in pinned if d in name_to_item and d != n}

    ordered = []
    seen = set()

    def visit(n):
        if n in seen:
            return
        seen.add(n)
        for dep in pinned_plan_deps(n):
            visit(dep)
        item = name_to_item.get(n)
        if item:
            ordered.append(item)

    visit(name)
    return ordered


_RPM_FILE_RE = re.compile(r"^(.*)-([^-]+)-([^-]+)\.([^.]+)\.rpm$")


def install_dep_on_vm(target):
    """在 VM 上安装依赖 RPM (保持已安装, 不卸载), 返回 (installed_pkg_names, output)。

    用于: 当验证 B 包依赖 A 包且 A 已通过验证时, 先安装 A 再验证 B。

    成功安装的依赖包保留在目标系统上 (不执行 dnf remove), 供下游包精确版本
    依赖 (如 yelp-devel 依赖 yelp = 2:3.34.0-1.oe1) 直接满足; 卸载会移除已
    验证的源版本包, 导致后续依赖它的包报 "nothing provides"。

    仅用 dnf install: 依赖缺失的包即使 --nodeps 强装, 实际运行时也会因缺失
    共享库/符号而功能不可用。一致性分析要求一律用 dnf 安装, 只有 dnf 能
    解析全部依赖才算兼容, 保证安装的包功能可用。

    逐个 RPM 单独安装 (而非单次事务装全部): 计划内依赖中有部分依赖可能
    只是被目标 OS 原生包满足 (如 dbus-daemon 依赖的 shadow, 22.03 自带
    shadow-4.9 即满足), 若把这类 20.03 RPM 与真实需要的依赖塞进同一事务,
    它会因自身的 ABI 依赖 (如 libsemanage.so.1, 22.03 仅提供 .so.2) 失败而
    拖垮整个事务, 导致真正需要的依赖 (如 dbus-libs) 也装不上。逐个安装可
    保证能装的依赖正常装上, 失败者不影响其它。

    返回实际安装成功的包名列表 (按 RPM 文件名解析包名, 仅统计 dnf 返回 0 的),
    供调用方只清理真正装上的 20.03 包, 避免误删目标 OS 原生包 (如 shadow)。
    跨包依赖解析通过拓扑序逐个安装保证 (被依赖者先装, 后续 dnf 可解析)。
    """
    mirror_base = target["mirror_base"].rstrip("/") + "/"
    out_buf = []
    installed_pkgs = []
    for rpm in target["rpms"]:
        url = mirror_base + rpm
        # 非交互 shell 不加载 /etc/profile (代理等), 先 source
        cmd = "[ -f /etc/profile ] && . /etc/profile >/dev/null 2>&1; dnf install -y " + url
        code, out = vm_exec.run_capture(cmd, deadline=600)
        out_buf.append(out)
        if code == 0:
            m = _RPM_FILE_RE.match(rpm)
            if m:
                installed_pkgs.append(m.group(1))
        else:
            print("[dep]   - %s 安装失败 (跳过, 不影响其它依赖)" % rpm)
    # 去重, 保序
    seen = set()
    installed_pkgs = [p for p in installed_pkgs if not (p in seen or seen.add(p))]
    return installed_pkgs, "\n".join(out_buf)


# --------------------------------------------------------------------------
# 通用用例生成 (非 SPECIFIC 的包)
# --------------------------------------------------------------------------
def generic_tests(name, meta):
    """按 catalog 的 files 清单生成通用功能用例。"""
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
    ]
    for b in bins[:3]:
        tests.append({
            "name": "二进制可用: %s" % b,
            "cmd": "command -v %s >/dev/null 2>&1" % shlex.quote(b),
            "timeout": 10,
        })
    if not bins:
        # 库: 检查 .so 文件存在
        sos = [f for f in files if f.endswith(".so") or ".so." in f.rsplit("/", 1)[-1]]
        if sos:
            for so in sos[:2]:
                tests.append({
                    "name": "库文件存在: %s" % os.path.basename(so),
                    "cmd": "test -f %s" % shlex.quote(so),
                    "timeout": 10,
                })
        else:
            # 兜底: 确认文件落盘
            tests.append({
                "name": "文件列表非空",
                "cmd": "rpm -ql %s 2>/dev/null | grep -q ." % shlex.quote(name),
                "timeout": 15,
            })
    return tests


def build_target(item, catalog_idx):
    """把 plan item 构造成 remote_runner 需要的目标定义。

    pkg_names 优先用 catalog 中各 RPM 的真实 NAME (rpm %{NAME}),
    以免文件名解析的包名与真实名大小写/拼写不一致时 `rpm -q` 误判
    (如文件名 clogV2-1.2.1 而真实包名为 clogv2)。缺省回退到解析名。

    源码包(.src.rpm)/调试包(debuginfo)已在 build_plan 中跳过, 不会进入此处。
    """
    name = item["name"]
    spec = reg.SPECIFIC.get(name)
    if spec:
        tests = spec["tests"]
        category = spec.get("category", "")
        description = spec.get("description", "")
    else:
        meta = catalog_idx.get(item["rpms"][0])
        # 用真实 RPM NAME 生成通用用例, 避免 rpm -q/rpm -ql 用到解析名(可能大小写不符)
        real_name = (meta or {}).get("name") or name
        tests = generic_tests(real_name, meta)
        category = ""
        description = (meta or {}).get("summary", "") or ""
    # 真实包名 (去重, 保序)
    real_names = []
    for rf in item["rpms"]:
        rn = (catalog_idx.get(rf) or {}).get("name")
        if rn and rn not in real_names:
            real_names.append(rn)
    pkg_names = real_names or item["pkg_names"]
    # 检测核心系统类库依赖，预装目标 OS 仓库中的兼容包
    all_requires = []
    for rpm_file in item["rpms"]:
        meta = catalog_idx.get(rpm_file, {})
        all_requires.extend(meta.get("requires") or [])
    compat_deps = reg.get_compat_install_pkgs(all_requires)
    if compat_deps:
        print("[compat] %s: 检测到核心系统类库依赖, 将从目标 OS (%s) 配置的 DNF 仓库预装兼容包: %s"
              % (name, TARGET_OS["name"], ", ".join(compat_deps)))
    return {
        "name": name,
        "category": category,
        "description": description,
        "mirror_base": MIRROR_BASE,
        "rpms": item["rpms"],
        "pkg_names": pkg_names,
        "tests": tests,
        "compat_deps": compat_deps,
    }


# --------------------------------------------------------------------------
# SSH 执行
# --------------------------------------------------------------------------
def _b64(obj):
    return base64.b64encode(json.dumps(obj, ensure_ascii=False).encode("utf-8")).decode("ascii")


def _parse_result_block(output):
    m = re.search(
        r"__OE_RESULT_JSON_BEGIN__\s*(.*?)\s*__OE_RESULT_JSON_END__",
        output, re.DOTALL,
    )
    if not m:
        return None
    try:
        return json.loads(m.group(1))
    except Exception as e:
        return {"overall": "error", "error": "json parse: %s" % e, "raw": output[-2000:]}


def upload_assets():
    """检查验证目标就绪, 并一次性上传 remote_runner.py 与所有测试资源。

    验证目标由 vm_config.yaml 的 `mode` (或 OE_VM_MODE) 决定:
      local_vm : 本机 QEMU 虚拟机 (vm_ctl.py 管理)
      remote   : SSH 直连远端目标 OS 服务器 (无需本机 VM)

    返回 True=就绪且上传完成; False=目标不可达 (已打印模式相关排查建议)。
    """
    print("[setup] 验证方式: %s" % vm_config.mode_label())
    if not vm_exec.target_ready():
        return False
    print("[setup] 上传 remote_runner.py 到验证目标 ...")
    vm_exec.scp_put(os.path.join(HERE, "remote_runner.py"), REMOTE_RUNNER)
    code = vm_exec.run_remote("chmod +x %s && mkdir -p %s" % (REMOTE_RUNNER, REMOTE_ASSET_DIR))
    if code != 0:
        print("[setup] 警告: 准备远程目录返回 %d" % code)
    for asset in reg.all_assets():
        local = os.path.join(HERE, "tests", asset)
        remote = REMOTE_ASSET_DIR + "/" + asset
        print("[setup]   上传 %s -> %s" % (asset, remote))
        vm_exec.scp_put(local, remote)
    print("[setup] 完成。")
    return True


def verify_target(target):
    """在验证目标上运行 remote_runner 验证单个目标, 返回结果 dict。"""
    name = target["name"]
    b64 = _b64(target)
    print("\n[verify] === %s ===" % name)
    exit_code, out = vm_exec.run_capture(
        "python3 %s %s" % (REMOTE_RUNNER, b64), deadline=1800,
    )
    result = _parse_result_block(out)
    if result is None:
        result = {
            "name": name,
            "overall": "error",
            "error": "no JSON block; ssh exit=%d" % exit_code,
            "raw_output_tail": out[-1500:],
        }
    print("[verify] %s -> overall=%s" % (name, result.get("overall")))
    return result


def gather_env():
    """采集验证目标系统环境信息 (PRETTY_NAME/内核/架构/RPM 版本 + 验证方式)。"""
    _, buf = vm_exec.run_capture(
        "grep PRETTY /etc/os-release; echo KERNEL=$(uname -r); "
        "echo ARCH=$(uname -m); echo RPMVER=$(rpm --version)", deadline=60,
    )
    info = {"pretty": TARGET_OS["name"], "kernel": "—", "arch": "aarch64", "rpm_ver": "—",
            "mode": vm_config.mode(), "mode_label": vm_config.mode_label(),
            "target": vm_config.target_desc()}
    for line in buf.splitlines():
        line = line.strip()
        if line.startswith("PRETTY_NAME="):
            info["pretty"] = line.split("=", 1)[1].strip().strip('"')
        elif line.startswith("KERNEL="):
            info["kernel"] = line.split("=", 1)[1].strip()
        elif line.startswith("ARCH="):
            info["arch"] = line.split("=", 1)[1].strip()
        elif line.startswith("RPMVER="):
            info["rpm_ver"] = line.split("=", 1)[1].strip()
    return info


# --------------------------------------------------------------------------
# 报告生成 (单包)
# --------------------------------------------------------------------------
def _status_label(overall):
    return {
        "pass": "通过", "partial": "部分通过", "test_failed": "测试失败",
        "install_failed": "安装失败", "download_failed": "下载失败",
        "corrupt": "包损坏", "disk_full": "磁盘空间不足",
        "no_tests": "无测试", "error": "执行异常", "unknown": "未知",
    }.get(overall, overall)


def _install_label(install):
    if not install:
        return "—", "—"
    return ("成功" if install.get("installed") else "失败"), install.get("duration", "—")


def _first_rpm_meta(result):
    rpms = result.get("rpms") or []
    if rpms and rpms[0].get("meta"):
        return rpms[0]["meta"]
    return {}


def _out_summary(s, n=200):
    if not s:
        return ""
    s = s.strip()
    s = re.sub(r"\n+", " | ", s)
    return s[:n] + ("…" if len(s) > n else "")


def generate_report(result, env_info):
    r = result
    name = r.get("name", "?")
    key = r.get("key", name)  # 多版本场景下用唯一 key 命名文件, 回退到 name
    meta = _first_rpm_meta(r)
    inst_label, inst_dur = _install_label(r.get("install"))
    tp = r.get("tests_passed", 0)
    tf = r.get("tests_failed", 0)
    tt = r.get("tests_total", 0)
    rate = "—" if tt == 0 else "%.0f%%" % (100.0 * tp / tt)
    now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    L = []
    L.append("# %s → %s 软件包兼容性验证报告 — %s" % (SOURCE_OS["name"], TARGET_OS["name"], name))
    L.append("")
    L.append("> 本报告由 `rpm-consistency-analysis` skill 自动生成。验证 %s 仓库中的 RPM 包能否在 %s (aarch64) 上正确安装并功能可用。" % (SOURCE_OS["name"], TARGET_OS["name"]))
    L.append("")

    L.append("## 环境信息")
    L.append("")
    L.append("| 项目 | 值 |")
    L.append("|---|---|")
    L.append("| 验证时间 | %s |" % now)
    L.append("| 验证方式 | %s |" % env_info.get("target", vm_config.target_desc()))
    L.append("| 目标系统 | %s |" % env_info.get("pretty", TARGET_OS["name"] + " aarch64"))
    L.append("| 内核 | %s |" % env_info.get("kernel", "—"))
    L.append("| 架构 | %s |" % env_info.get("arch", "aarch64"))
    L.append("| RPM 版本 | %s |" % env_info.get("rpm_ver", "—"))
    L.append("| 包来源 | %s |" % SOURCE_DESC)
    L.append("| 安装方式 | `dnf install -y <rpm-url/local>` (依赖由目标 OS 仓库解析) |")
    L.append("| 测试方式 | 每用例以 `sh -c` 执行, 通过条件为 exit code == 0 |")
    L.append("")

    L.append("## 一、总体结论")
    L.append("")
    L.append("- 验证包: **%s**" % name)
    L.append("- 安装结果: **%s**" % inst_label)
    L.append("- 用例总数: **%d**, 通过 **%d**, 失败 **%d**, 通过率 **%s**" % (tt, tp, tf, rate))
    L.append("- 总体结论: **%s**" % _status_label(r.get("overall", "unknown")))
    L.append("")

    L.append("## 二、汇总表")
    L.append("")
    L.append("| 包名 | 版本 | 架构 | 类别 | 安装结果 | 安装耗时 | 用例总数 | 通过 | 失败 | 通过率 | 总体结论 |")
    L.append("|---|---|---|---|---|---|---|---|---|---|---|")
    L.append("| %s | %s | %s | %s | %s | %ss | %s | %s | %s | %s | %s |" % (
        name, meta.get("version", "—"), meta.get("arch", "aarch64"),
        r.get("category", ""), inst_label,
        "%s" % inst_dur if inst_dur != "—" else "—",
        str(tt), str(tp), str(tf), rate,
        _status_label(r.get("overall", "unknown")),
    ))
    L.append("")

    L.append("## 三、逐包详情")
    L.append("")
    L.append("### %s" % name)
    L.append("")
    L.append("**描述**: %s" % r.get("description", ""))
    L.append("")
    L.append("**RPM 元数据**:")
    L.append("")
    L.append("| 字段 | 值 |")
    L.append("|---|---|")
    for k, label in [("name", "包名"), ("version", "版本"), ("release", "发行号"),
                     ("arch", "架构"), ("summary", "摘要"), ("vendor", "供应商"),
                     ("license", "许可证"), ("url", "URL"), ("size_human", "RPM 大小")]:
        v = meta.get(k, "—")
        if k == "size" and v:
            v = "—"
        L.append("| %s | %s |" % (label, v))
    reqs = meta.get("requires") or []
    if reqs:
        L.append("")
        L.append("**主要依赖** (rpm -qpR 摘要, 已过滤 rpmlib/config 等):")
        L.append("")
        L.append("```\n%s\n```" % "\n".join(reqs[:25]))
    rpm_files = r.get("rpms") or []
    if rpm_files:
        L.append("")
        L.append("**验证的 RPM 文件**:")
        L.append("")
        L.append("| 文件 | 大小 | 下载 |")
        L.append("|---|---|---|")
        for rf in rpm_files:
            dl = rf.get("download", {})
            dlstat = "成功" if dl.get("exit") == 0 else "失败(%s)" % dl.get("exit")
            L.append("| %s | %s | %s |" % (
                rf.get("file"), (rf.get("meta") or {}).get("size_human", "—"), dlstat))
    # 兼容依赖预装
    compat = r.get("compat_deps") or []
    compat_inst = r.get("compat_install") or {}
    if compat:
        L.append("")
        target_name = env_info.get("pretty") or TARGET_OS["name"]
        L.append("**兼容依赖预装** (从验证目标 %s 配置的 DNF 仓库安装核心系统类库):" % target_name)
        L.append("")
        L.append("| 安装包 | 结果 | 耗时 |")
        L.append("|---|---|---|")
        inst_map = {}
        for ir in compat_inst.get("results", []):
            inst_map[ir["pkg"]] = ir
        for dep in compat:
            if isinstance(dep, dict):
                pkgs_list = dep.get("install_pkgs") or (
                    [dep["install_pkg"]] if dep.get("install_pkg") else [])
            else:
                pkgs_list = [dep]
            for p in pkgs_list:
                ir = inst_map.get(p, {})
                status = "—" if not ir else (
                    "成功" if ir.get("exit") == 0 else "失败(%s)" % ir.get("exit"))
                L.append("| %s | %s | %ss |" % (p, status, ir.get("duration", "—")))
        L.append("")
    inst = r.get("install") or {}
    L.append("")
    L.append("**安装结果**:")
    L.append("")
    if inst.get("used_nodeps"):
        L.append("- 安装命令: `rpm -ivh --nodeps --force <rpm文件>` (dnf 失败后回退, 已弃用)")
    else:
        L.append("- 安装命令: `dnf install -y <rpm文件>` (依赖由目标 OS 仓库解析, 不使用 --nodeps)")
    L.append("- 退出码: %s" % inst.get("exit", "—"))
    L.append("- 耗时: %ss" % inst.get("duration", "—"))
    L.append("- 安装后 `rpm -q`: %s" % inst.get("query", "—"))
    L.append("- 实际安装: %s" % ("成功" if inst.get("installed") else "失败"))
    inst_out = (inst.get("stdout", "") + "\n" + inst.get("stderr", "")).strip()
    if inst_out:
        L.append("")
        L.append("<details><summary>安装输出 (摘要)</summary>")
        L.append("")
        L.append("```\n%s\n```" % inst_out[-2500:])
        L.append("")
        L.append("</details>")
    tests = r.get("tests") or []
    if tests:
        L.append("")
        L.append("**功能测试**:")
        L.append("")
        L.append("| # | 测试用例 | 命令 | 结果 | 耗时 | 输出摘要 |")
        L.append("|---|---|---|---|---|---|")
        for j, t in enumerate(tests, 1):
            ok = t.get("result") == "pass"
            emoji = "通过" if ok else "失败"
            out_sum = _out_summary(t.get("stdout", "") or t.get("stderr", ""), 160)
            cmd = t.get("cmd", "")
            cmd_short = cmd if len(cmd) <= 120 else cmd[:117] + "…"
            L.append("| %d | %s | `%s` | %s | %ss | %s |" % (
                j, t.get("name", ""), cmd_short, emoji, t.get("duration", "—"), out_sum))
    else:
        L.append("")
        L.append("**功能测试**: (无, 已跳过)")
    if r.get("overall") in ("error",) and r.get("error"):
        L.append("")
        L.append("**异常**: %s" % r.get("error"))
    L.append("")

    L.append("## 四、结论与建议")
    L.append("")
    overall = r.get("overall", "unknown")
    if overall == "pass":
        L.append("- **%s** 在 %s aarch64 上安装成功且全部功能用例通过, 视为兼容。" % (name, TARGET_OS["name"]))
    elif overall == "partial":
        L.append("- **%s** 安装成功但部分功能用例未通过, 视为部分兼容, 需关注失败用例。" % name)
    elif overall == "install_failed":
        L.append("- **%s** 安装失败, 可能存在依赖/冲突不兼容, 需检查安装输出。" % name)
    elif overall == "download_failed":
        L.append("- **%s** 下载失败, 需检查仓库可达性。" % name)
    elif overall == "corrupt":
        L.append("- **%s** RPM 包完整性校验失败 (rpm -K digest 不通过), 文件可能损坏/被篡改, 需重新下载或检查仓库。" % name)
    elif overall == "disk_full":
        L.append("- **%s** 验证目标磁盘空间不足, 需清理空间后重试。" % name)
    elif overall == "test_failed":
        L.append("- **%s** 安装成功但全部功能用例未通过, 视为不兼容。" % name)
    else:
        L.append("- **%s** 验证异常或未确定, 需人工排查。" % name)
    L.append("")
    L.append("---")
    L.append("")
    L.append("*本报告与原始结果 JSON (`results_%s.json`) 保存在 `%s` 目录下。*" % (key, REPORTS_DIR))
    return "\n".join(L)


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
    """解析命令行: 包名(可多个) / --force / --limit N / --range N:M / --new-run。"""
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


def copy_data_files(src_dir):
    """从 src_dir 拷贝数据文件 (packages.json/catalog.json) 到当前 REPORTS_DIR。"""
    if not os.path.isdir(src_dir):
        return 0
    n = 0
    for name in ("packages.json", "catalog.json"):
        s = os.path.join(src_dir, name)
        if os.path.isfile(s):
            import shutil
            shutil.copy2(s, os.path.join(REPORTS_DIR, name))
            n += 1
    return n


def apply_range(to_test, all_pkgs, range_start, range_end, pkg_data):
    """对 packages 清单按 name 排序后截取第 range_start 到 range_end 个 (1-indexed),
    同时从 all_pkgs 中保留对应条目 (供 find_pkg_file 查找)。

    返回 (sliced_to_test, sliced_all_pkgs)。
    range_start/range_end 为 None 时不截取, 原样返回。
    """
    if range_start is None or range_end is None:
        return to_test, all_pkgs
    # 按 name 排序 (与 fetch_packages 输出一致)
    sorted_pkgs = sorted(pkg_data.get("packages", []), key=lambda p: (p.get("name", ""), p.get("arch", "")))
    total = len(sorted_pkgs)
    # 1-indexed -> 0-indexed slice
    s = max(range_start - 1, 0)
    e = min(range_end, total)
    sliced = sorted_pkgs[s:e]
    sliced_names = {(p.get("name"), p.get("arch")) for p in sliced}
    # to_test 与 all_pkgs 都截取到范围内的包
    sliced_to_test = [p for p in to_test if (p.get("name"), p.get("arch")) in sliced_names]
    sliced_all_pkgs = [p for p in all_pkgs if (p.get("name"), p.get("arch")) in sliced_names]
    print("[range] 仓库清单按 name 排序后截取第 %d:%d (共 %d 个, 总 %d), 截取后 %d 个候选包"
          % (range_start, range_end, e - s, total, len(sliced_to_test)))
    return sliced_to_test, sliced_all_pkgs


def main():
    global REPORTS_DIR, PACKAGES_JSON, CATALOG_JSON
    only, force, limit, range_start, range_end, new_run = parse_args(sys.argv[1:])
    if new_run:
        # 强制新建时间戳目录, 并把上一会话的数据文件拷贝过来
        prev = report_dir.previous_run_dir()
        REPORTS_DIR = report_dir.resolve(force_new=True)
        PACKAGES_JSON = os.path.join(REPORTS_DIR, "packages.json")
        CATALOG_JSON = os.path.join(REPORTS_DIR, "catalog.json")
        copied = copy_data_files(prev) if prev else 0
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
    to_test, all_pkgs, pkg_data = load_packages()
    catalog_idx = load_catalog_index()

    # --range 截取: 从 packages.json 的 range 字段或命令行 --range 读取
    # 命令行显式指定优先级更高
    if range_start is None and range_end is None:
        rng = pkg_data.get("range")
        if rng and isinstance(rng, dict):
            range_start = rng.get("start")
            range_end = rng.get("end")
    if range_start is not None and range_end is not None:
        to_test, all_pkgs = apply_range(to_test, all_pkgs, range_start, range_end, pkg_data)

    full_plan = build_plan(to_test, all_pkgs, catalog_idx)

    # 检测计划内包间依赖关系
    deps_map = detect_plan_dependencies(full_plan, catalog_idx)

    # 若指定了 only, 扩展为包含其计划内依赖
    if only:
        only = expand_only_with_deps(only, full_plan, deps_map)

    plan = full_plan
    if only:
        plan = [p for p in plan if p["name"] in only]

    # 拓扑排序: 被依赖的包排在前面
    plan = topo_sort_plan(plan, deps_map)
    name_to_item = {item["name"]: item for item in full_plan}

    # 统计: 总包数与跳过原因分类
    total_pkgs = len(all_pkgs)
    skip_reasons = {}
    for p in all_pkgs:
        skip, reason = reg.should_skip(p.get("name", ""), p.get("file", ""))
        if skip:
            skip_reasons[reason] = skip_reasons.get(reason, 0) + 1
    print("[plan] 总包数 %d, 跳过 %d (源码包/调试包/核心系统类库); 本次计划目标 %d 个"
          % (total_pkgs, sum(skip_reasons.values()), len(plan)))
    for reason, cnt in sorted(skip_reasons.items(), key=lambda x: -x[1]):
        print("[plan]   - %d 个: %s" % (cnt, reason))
    dep_pkg_count = sum(1 for item in plan if deps_map.get(item["name"]))
    if dep_pkg_count:
        print("[plan] 检测到 %d 个包存在计划内依赖, 将按拓扑序验证并自动安装已通过验证的依赖"
              % dep_pkg_count)
        for item in plan:
            deps = deps_map.get(item["name"])
            if deps:
                print("[plan]   %s -> 依赖: %s" % (item["name"], ", ".join(deps)))

    if not upload_assets():
        return 1
    env_info = gather_env()
    print("[env] %s | kernel=%s | arch=%s | rpm=%s"
          % (env_info.get("pretty"), env_info.get("kernel"),
             env_info.get("arch"), env_info.get("rpm_ver")))

    verified_results = {}  # name -> result dict (用于依赖安装判断)
    processed = 0
    skipped = 0
    for item in plan:
        name = item["name"]
        key = item.get("key", name)
        md_path = os.path.join(REPORTS_DIR, "report_%s.md" % key)
        if os.path.exists(md_path) and not (force and name in only):
            print("[skip] %s 已有报告, 跳过" % key)
            existing = load_existing_result(key)
            if existing:
                verified_results[name] = existing
            skipped += 1
            continue

        # 安装已通过验证的计划内依赖: 仅预装「精确版本锁定」的源版本依赖链
        # (无版本/>= 依赖由目标 OS 原生包满足, 预装 20.03 RPM 会降级原生包并污染验证)
        dep_chain = exact_pinned_closure(name, deps_map, name_to_item, catalog_idx)
        dep_items = []  # 待安装的依赖目标 (除目标包自身外)
        dep_names = []  # 依赖包名 (保留记录, 安装后不卸载)
        for dep_item in dep_chain:
            dep_name = dep_item["name"]
            if dep_name == name:
                continue
            dep_result = verified_results.get(dep_name)
            if dep_result and dep_result.get("overall") == "pass":
                dep_items.append(dep_item)
                dep_names.append(dep_name)
            elif dep_result:
                print("[dep] 警告: 依赖 %s 验证未通过 (%s), %s 可能也会失败" % (
                    dep_name, dep_result.get("overall"), name))

        installed_deps = []  # [(dep_name, dep_pkg_names)]
        if dep_items:
            dep_target = build_target(
                {"name": dep_items[-1]["name"], "rpms": [r for it in dep_items for r in it["rpms"]],
                 "pkg_names": [p for it in dep_items for p in (it.get("pkg_names") or [it["name"]])]},
                catalog_idx)
            print("[dep] 安装依赖 %s (已通过验证) 以便验证 %s ..." % (", ".join(dep_names), name))
            installed_pkgs, out = install_dep_on_vm(dep_target)
            if installed_pkgs:
                installed_deps.append((",".join(dep_names), installed_pkgs))
                print("[dep] 依赖安装成功: %s" % ", ".join(installed_pkgs))
            else:
                print("[dep] 警告: 依赖 %s 全部安装失败, %s 可能也会失败" % (", ".join(dep_names), name))

        # 验证目标包
        try:
            target = build_target(item, catalog_idx)
            result = verify_target(target)
        except Exception as e:
            result = {"name": name, "overall": "error",
                      "error": "orchestrator: %s" % e, "rpms": [],
                      "install": None, "tests": [], "cleanup": None}
            print("[error] %s 编排异常: %s" % (name, e))

        # 依赖包保留不卸载: 成功安装的源版本包 (含预装的计划内依赖) 均保留
        # 在目标系统上, 供下游包精确版本依赖 (如 yelp-devel 依赖 yelp = 2:3.34.0-1.oe1)
        # 直接满足。卸载会移除已验证的源版本包, 导致后续依赖它的包报 "nothing provides"。

        # 立即落盘 (完成一个存一个)
        result["key"] = key  # 供 generate_report 引用文件名
        report = generate_report(result, env_info)
        with open(md_path, "w", encoding="utf-8") as f:
            f.write(report)
        json_path = os.path.join(REPORTS_DIR, "results_%s.json" % key)
        with open(json_path, "w", encoding="utf-8") as f:
            json.dump({"env": env_info, "result": result}, f, ensure_ascii=False, indent=2)
        verified_results[name] = result
        processed += 1
        print("[done] %d 已保存 %s (overall=%s)"
              % (processed, md_path, result.get("overall")))
        if limit and processed >= limit:
            print("[limit] 达到 --limit=%d, 停止" % limit)
            break

    print("\n[summary] 本次处理 %d, 跳过已完成 %d" % (processed, skipped))
    return 0


if __name__ == "__main__":
    sys.exit(main())
