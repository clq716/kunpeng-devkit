#!/usr/bin/env python3
"""汇总 <工作目录>/reports_YYYYMMDD_HHMM/results_*.json, 生成全量包索引报告 report_summary.md。

读取每个 results_<name>.json 的 result, 汇总成:
  - 环境信息
  - 总体结论 (通过/失败计数)
  - 全量汇总表 (按包名字母序, 含跳转链接到 report_<name>.md)
  - 安装失败清单 (含根因摘要)
  - 通过清单
  - 结论与建议

用法:
  python3 gen_summary.py                  # 汇总当前会话时间戳目录
  python3 gen_summary.py --dir reports_20261020_0930   # 汇总指定历史时间戳目录
  python3 gen_summary.py --out ../report_summary.md    # 输出到指定文件 (或目录), 链接按相对路径指向逐包报告
输出: 默认 <工作目录>/reports_YYYYMMDD_HHMM/report_summary.md (时间戳目录, 精确到分;
      也可通过 OE_REPORTS_DIR 显式覆盖报告目录, --out 显式覆盖输出位置)
"""
import glob
import json
import os
import re
import sys
import urllib.parse

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import test_registry as reg  # should_skip / is_source_rpm / is_debuginfo
import vm_config  # vm_config.yaml 配置加载 + 时间戳报告目录 (reports_YYYYMMDD_HHMM/, 原 report_dir.py)

# 默认汇总当前会话时间戳目录; --dir 可指定历史时间戳目录 (相对工作目录或绝对路径)
REPORTS_DIR = vm_config.resolve_reports_dir()
PACKAGES_JSON = os.path.join(REPORTS_DIR, "packages.json")
OUT_PATH = os.path.join(REPORTS_DIR, "report_summary.md")
MIRROR_BASE = vm_config.mirror_base()
SOURCE_OS = vm_config.source_os()
TARGET_OS = vm_config.target_os()
SOURCE_DESC = vm_config.source_desc()  # RPM 来源描述 (本地目录 / 源仓库 URL)


def report_link(stem):
    """逐包报告 report_<stem>.md 的链接, 相对于汇总报告所在目录; 报告文件不存在时不输出链接"""
    target = os.path.join(REPORTS_DIR, "report_%s.md" % stem)
    if not os.path.isfile(target):
        return "（缺少报告）"
    rel = os.path.relpath(target, os.path.dirname(os.path.abspath(OUT_PATH)))
    return "[查看](%s)" % urllib.parse.quote(rel.replace(os.sep, "/"), safe="/")

_STATUS = {
    "pass": "通过", "partial": "部分通过", "test_failed": "测试失败",
    "install_failed": "安装失败", "download_failed": "下载失败",
    "corrupt": "包损坏", "disk_full": "磁盘空间不足",
    "no_tests": "无测试", "error": "执行异常",
    "unknown": "未知", "timeout": "验证超时",
}


def status_label(o):
    return _STATUS.get(o, o)


def first_meta(r):
    rpms = r.get("rpms") or []
    if rpms and rpms[0].get("meta"):
        return rpms[0]["meta"]
    return {}


def failure_reason(r):
    inst = r.get("install") or {}
    s = (inst.get("stderr", "") + "\n" + inst.get("stdout", ""))
    s = s.replace("\r", "")
    # PREIN scriptlet
    if re.search(r"Error in PREIN scriptlet", s):
        return "PREIN 脚本失败"
    # file conflict (transaction test)
    m = re.search(r"file ([^ ]+) from install of [^\n]+conflicts[^\n]*", s)
    if m:
        return "文件冲突: %s" % m.group(1)
    if re.search(r"Transaction test error", s):
        m = re.search(r"file ([^ ]+)[^\n]*conflicts", s)
        return "文件冲突: %s" % (m.group(1) if m else "(transaction test)")
    # nothing provides
    m = re.search(r"nothing provides ([^\n]+?) needed by", s)
    if m:
        return "依赖缺失: %s" % m.group(1).strip()[:80]
    if re.search(r"conflicting requests", s):
        # try to find a more specific line
        m = re.search(r"nothing provides ([^\n]+)", s)
        if m:
            return "依赖缺失: %s" % m.group(1).strip()[:80]
        return "依赖冲突 (conflicting requests)"
    m = re.search(r"no package provides ([^\n]+)", s)
    if m:
        return "依赖缺失: %s" % m.group(1).strip()[:80]
    # fallback: last non-empty line
    lines = [ln.strip() for ln in s.splitlines() if ln.strip()]
    return lines[-1][:100] if lines else "—"


def load_results():
    """只加载 packages.json 中 680 个包对应的 results, 忽略旧的组件级报告。"""
    valid_stems = set()
    if os.path.exists(PACKAGES_JSON):
        try:
            pkg_data = json.load(open(PACKAGES_JSON, encoding="utf-8"))
            for e in pkg_data.get("packages", []):
                stem = re.sub(r"\.rpm$", "", e.get("file", ""))
                if stem:
                    valid_stems.add(stem)
        except Exception:
            pass
    rows = []
    env = None
    for f in sorted(glob.glob(os.path.join(REPORTS_DIR, "results_*.json"))):
        base = os.path.basename(f)
        m = re.match(r"^results_(.+)\.json$", base)
        stem = m.group(1) if m else ""
        if valid_stems and stem not in valid_stems:
            continue
        try:
            d = json.load(open(f, encoding="utf-8"))
        except Exception:
            continue
        if "result" not in d:
            continue
        r = d["result"]
        r["_file_stem"] = stem
        if env is None:
            env = d.get("env", {})
        rows.append(r)
    rows.sort(key=lambda r: r.get("_file_stem", r.get("name", "")))
    return rows, env


def _fail_category(r):
    """对 install_failed 包进行失败原因分类。"""
    inst = r.get("install") or {}
    s = (inst.get("stderr", "") + "\n" + inst.get("stdout", ""))
    s_low = s.lower()
    if inst.get("timed_out"):
        return "安装超时"
    if "nothing provides" in s_low or "no package provides" in s_low:
        return "依赖缺失"
    if re.search(r"file .+ from install of .+conflicts", s_low) or "transaction test error" in s_low:
        return "文件冲突"
    if "is already installed" in s_low or "already installed" in s_low:
        return "已安装(版本冲突)"
    if "architecture" in s_low or "incompat" in s_low:
        return "架构不兼容"
    if "no space" in s_low or "disk" in s_low:
        return "磁盘空间不足"
    if "error in prein" in s_low or "scriptlet" in s_low:
        return "脚本执行失败"
    return "其他"


def _missing_deps(r):
    """提取缺失的依赖列表。"""
    inst = r.get("install") or {}
    s = inst.get("stderr", "") + "\n" + inst.get("stdout", "")
    deps = []
    for m in re.finditer(r"nothing provides ([^\n]+?)(?: needed by|$)", s):
        dep = m.group(1).strip()
        if dep and dep not in deps:
            deps.append(dep)
    return deps[:5]


def load_skipped():
    """从 packages.json 提取被跳过的包, 按跳过原因分类。

    返回: list[dict], 每项含 name/file/reason/category。
      category 为 'source' / 'debuginfo' / 'system' 之一。
    """
    if not os.path.exists(PACKAGES_JSON):
        return []
    try:
        pkg_data = json.load(open(PACKAGES_JSON, encoding="utf-8"))
    except Exception:
        return []
    skipped = []
    for e in pkg_data.get("packages", []):
        name = e.get("name", "")
        fname = e.get("file", "")
        skip, reason = reg.should_skip(name, fname)
        if not skip:
            continue
        if reason == reg.SKIP_REASON_SOURCE:
            cat = "source"
        elif reason == reg.SKIP_REASON_DEBUGINFO:
            cat = "debuginfo"
        else:
            cat = "system"
        skipped.append({
            "name": name,
            "file": fname,
            "reason": reason,
            "category": cat,
        })
    skipped.sort(key=lambda x: (x["category"], x["name"]))
    return skipped


def generate(rows, env, skipped):
    now_rows = rows
    n = len(now_rows)
    n_pass = sum(1 for r in now_rows if r.get("overall") == "pass")
    n_fail = sum(1 for r in now_rows if r.get("overall") == "install_failed")
    n_partial = sum(1 for r in now_rows if r.get("overall") == "partial")
    n_timeout = sum(1 for r in now_rows if r.get("overall") == "timeout")
    n_dl_fail = sum(1 for r in now_rows if r.get("overall") == "download_failed")
    n_corrupt = sum(1 for r in now_rows if r.get("overall") == "corrupt")
    n_disk_full = sum(1 for r in now_rows if r.get("overall") == "disk_full")
    n_install_ok = sum(1 for r in now_rows if (r.get("install") or {}).get("installed"))
    n_effective = n  # 实际验证的包数 (不含跳过的包)

    # 跳过包统计
    skip_source = [s for s in skipped if s["category"] == "source"]
    skip_debug = [s for s in skipped if s["category"] == "debuginfo"]
    skip_system = [s for s in skipped if s["category"] == "system"]
    n_skip = len(skipped)
    n_total = n + n_skip  # 仓库总包数

    L = []
    L.append("# %s → %s 软件包兼容性验证 — 汇总索引报告" % (SOURCE_OS["name"], TARGET_OS["name"]))
    L.append("")
    if os.path.dirname(os.path.abspath(OUT_PATH)) == os.path.abspath(REPORTS_DIR):
        where = "每个包的详细报告见同目录 `report_<包名>.md` 与 `results_<包名>.json`。"
    else:
        where = "每个包的详细报告 `report_<包名>.md` 与 `results_<包名>.json` 保存在 `%s`，下表「查看」链接为相对路径。" % REPORTS_DIR
    L.append("> 本报告汇总 %d 个 RPM 包在 %s (aarch64) 上的验证结论。%s" % (n, TARGET_OS["name"], where))
    L.append("")

    # env
    L.append("## 环境信息")
    L.append("")
    L.append("| 项目 | 值 |")
    L.append("|---|---|")
    L.append("| 目标系统 | %s |" % (env or {}).get("pretty", TARGET_OS["name"] + " aarch64"))
    L.append("| 验证方式 | %s |" % (env or {}).get("target", vm_config.target_desc()))
    L.append("| 内核 | %s |" % (env or {}).get("kernel", "—"))
    L.append("| 架构 | %s |" % (env or {}).get("arch", "aarch64"))
    L.append("| RPM 版本 | %s |" % (env or {}).get("rpm_ver", "—"))
    L.append("| 包来源 | %s |" % SOURCE_DESC)
    L.append("| 源包总数 | %d 个 RPM 文件 (验证 %d, 跳过 %d) |" % (n_total, n, n_skip))
    L.append("| 安装方式 | `dnf install -y <rpm-url>` (依赖由目标 OS 仓库解析) |")
    L.append("| 跳过策略 | 源码包(.src.rpm)/调试包(debuginfo)/核心系统类库 跳过验证, 原因见“跳过清单” |")
    L.append("| 测试方式 | 每用例以 `sh -c` 执行, 通过条件为 exit code == 0 |")
    L.append("| 超时策略 | 单包验证 5 分钟超时跳过, 最后统一重试 (10 分钟) |")
    L.append("")

    # overall
    rate = "%.1f%%" % (100.0 * n_pass / n_effective) if n_effective else "—"
    L.append("## 一、总体结论")
    L.append("")
    L.append("| 指标 | 数量 | 占比 |")
    L.append("|---|---|---|")
    L.append("| 仓库总包数 | **%d** | 100%% |" % n_total)
    L.append("| 实际验证包数 | **%d** | %.1f%% |" % (n, 100.0 * n / n_total if n_total else 0))
    L.append("| 跳过验证包数 | **%d** | %.1f%% |" % (n_skip, 100.0 * n_skip / n_total if n_total else 0))
    L.append("|   - 源码包 (.src.rpm) | **%d** | — |" % len(skip_source))
    L.append("|   - 调试符号包 (debuginfo) | **%d** | — |" % len(skip_debug))
    L.append("|   - 核心系统类库 | **%d** | — |" % len(skip_system))
    L.append("| ✅ 完全兼容 (安装+功能通过) | **%d** | %.1f%% |" % (n_pass, 100.0 * n_pass / n_effective if n_effective else 0))
    L.append("| ❌ 安装失败 (不兼容) | **%d** | %.1f%% |" % (n_fail, 100.0 * n_fail / n_effective if n_effective else 0))
    if n_timeout:
        L.append("| ⏱️ 验证超时 (大包) | **%d** | %.1f%% |" % (n_timeout, 100.0 * n_timeout / n_effective if n_effective else 0))
    L.append("| 📥 下载失败 | **%d** | %.1f%% |" % (n_dl_fail, 100.0 * n_dl_fail / n_effective if n_effective else 0))
    if n_corrupt:
        L.append("| 🧨 RPM 包损坏 | **%d** | %.1f%% |" % (n_corrupt, 100.0 * n_corrupt / n_effective if n_effective else 0))
    if n_disk_full:
        L.append("| 💾 磁盘空间不足 | **%d** | %.1f%% |" % (n_disk_full, 100.0 * n_disk_full / n_effective if n_effective else 0))
    L.append("")
    L.append("- **整体兼容通过率: %s**" % rate)
    L.append("- 安装成功数 (含功能测试通过): **%d / %d**" % (n_install_ok, n_effective))
    L.append("")

    # failure reason analysis
    failed = [r for r in now_rows if r.get("overall") == "install_failed"]
    fail_cats = {}
    for r in failed:
        cat = _fail_category(r)
        fail_cats.setdefault(cat, []).append(r)
    L.append("## 二、安装失败原因分析（%d 个）" % len(failed))
    L.append("")
    L.append("| 失败原因 | 数量 | 占比 |")
    L.append("|---|---|---|")
    for cat in sorted(fail_cats.keys(), key=lambda k: -len(fail_cats[k])):
        cnt = len(fail_cats[cat])
        L.append("| %s | %d | %.1f%% |" % (cat, cnt, 100.0 * cnt / len(failed) if failed else 0))
    L.append("")
    # 缺失依赖 TOP
    dep_freq = {}
    for r in failed:
        for dep in _missing_deps(r):
            dep_name = dep.strip()
            dep_freq[dep_name] = dep_freq.get(dep_name, 0) + 1
    if dep_freq:
        L.append("### 缺失依赖 TOP 15")
        L.append("")
        L.append("| # | 缺失依赖 | 影响包数 |")
        L.append("|---|---|---|")
        for i, (dep, cnt) in enumerate(sorted(dep_freq.items(), key=lambda x: -x[1])[:15], 1):
            L.append("| %d | `%s` | %d |" % (i, dep, cnt))
        L.append("")

    # summary table
    L.append("## 三、全量汇总表（按包名字母序）")
    L.append("")
    L.append("| # | 包名 | 版本 | 架构 | 安装结果 | 用例总数 | 通过 | 失败 | 通过率 | 总体结论 | 详细报告 |")
    L.append("|---|---|---|---|---|---|---|---|---|---|---|")
    for i, r in enumerate(now_rows, 1):
        meta = first_meta(r)
        inst = r.get("install") or {}
        ov = r.get("overall", "unknown")
        if ov == "skipped":
            ilabel = "N/A"
        elif inst.get("installed"):
            ilabel = "成功"
        elif ov == "corrupt":
            ilabel = "包损坏"
        elif ov == "disk_full":
            ilabel = "磁盘不足"
        elif inst.get("timed_out"):
            ilabel = "超时"
        else:
            ilabel = "失败"
        tt = r.get("tests_total", 0)
        tp = r.get("tests_passed", 0)
        tf = r.get("tests_failed", 0)
        rr = "—" if tt == 0 else "%.0f%%" % (100.0 * tp / tt)
        stem = r.get("_file_stem", r.get("name", "?"))
        name = r.get("name", stem)
        L.append("| %d | %s | %s | %s | %s | %s | %s | %s | %s | %s | %s |" % (
            i, name, meta.get("version", "—"), meta.get("arch", "—"),
            ilabel, str(tt), str(tp), str(tf), rr,
            status_label(ov), report_link(stem),
        ))
    L.append("")

    # failed list
    if failed:
        L.append("## 四、安装失败清单（%d 个，按包名字母序）" % len(failed))
        L.append("")
        L.append("| # | 包名 | 版本 | 失败原因分类 | 失败根因摘要 | 详细报告 |")
        L.append("|---|---|---|---|---|---|")
        for i, r in enumerate(failed, 1):
            meta = first_meta(r)
            stem = r.get("_file_stem", r.get("name", "?"))
            name = r.get("name", stem)
            L.append("| %d | %s | %s | %s | %s | %s |" % (
                i, name, meta.get("version", "—"), _fail_category(r), failure_reason(r), report_link(stem)))
        L.append("")

    # 跳过清单
    if skipped:
        L.append("## 五、跳过验证清单（%d 个）" % n_skip)
        L.append("")
        L.append("以下包未纳入验证, 按跳过原因分类列出:")
        L.append("")
        # 源码包
        if skip_source:
            L.append("### 源码包 (.src.rpm) — %d 个" % len(skip_source))
            L.append("")
            L.append("源码包不含可安装的二进制文件, 需用 `rpmbuild --rebuild` 编译后才能安装。")
            L.append("编译环境复杂且耗时, 不纳入兼容性验证范围。")
            L.append("")
            L.append("| # | 包名 | RPM 文件 | 跳过原因 |")
            L.append("|---|---|---|---|")
            for i, s in enumerate(skip_source, 1):
                L.append("| %d | %s | %s | %s |" % (i, s["name"], s["file"], s["reason"]))
            L.append("")
        # 调试包
        if skip_debug:
            L.append("### 调试符号包 (debuginfo/debugsource) — %d 个" % len(skip_debug))
            L.append("")
            L.append("调试包仅含调试符号与源码文件 (安装到 `/usr/lib/debug/`), 不提供可执行功能,")
            L.append("无法做有意义的功能测试, 不纳入兼容性验证范围。")
            L.append("")
            L.append("| # | 包名 | RPM 文件 | 跳过原因 |")
            L.append("|---|---|---|---|")
            for i, s in enumerate(skip_debug, 1):
                L.append("| %d | %s | %s | %s |" % (i, s["name"], s["file"], s["reason"]))
            L.append("")
        # 核心系统类库
        if skip_system:
            L.append("### 核心系统类库 — %d 个" % len(skip_system))
            L.append("")
            L.append("这些包是目标 OS 的核心系统组件 (kernel/glibc/bash/systemd 等),")
            L.append("安装旧版本会降级/冲突核心包, 风险极高, 跳过验证。")
            L.append("")
            L.append("| # | 包名 | RPM 文件 | 跳过原因 |")
            L.append("|---|---|---|---|")
            for i, s in enumerate(skip_system, 1):
                L.append("| %d | %s | %s | %s |" % (i, s["name"], s["file"], s["reason"]))
            L.append("")

    # timeout / download_failed / corrupt / disk_full
    special = [r for r in now_rows if r.get("overall") in ("timeout", "download_failed", "corrupt", "disk_full")]
    if special:
        L.append("## 六、异常清单（超时/下载失败/包损坏/磁盘不足，%d 个）" % len(special))
        L.append("")
        L.append("| # | 包名 | 类型 | 说明 | 详细报告 |")
        L.append("|---|---|---|---|---|")
        for i, r in enumerate(special, 1):
            stem = r.get("_file_stem", r.get("name", "?"))
            name = r.get("name", stem)
            ov = r.get("overall")
            if ov == "timeout":
                desc = "包体积过大, 5min+10min 重试均超时"
            elif ov == "corrupt":
                desc = "RPM 完整性校验失败 (rpm -K digest 不通过), 文件损坏/被篡改"
            elif ov == "disk_full":
                desc = "验证目标磁盘空间不足 (需清理后重试)"
            else:
                desc = "远程仓库下载失败 (可能包不存在)"
            L.append("| %d | %s | %s | %s | %s |" % (
                i, name, status_label(ov), desc, report_link(stem)))
        L.append("")

    # pass list
    passed = [r for r in now_rows if r.get("overall") == "pass"]
    if passed:
        L.append("## 七、通过清单（%d 个，按包名字母序）" % len(passed))
        L.append("")
        L.append("| # | 包名 | 版本 | 架构 | 安装耗时 | 用例数 | 通过率 | 详细报告 |")
        L.append("|---|---|---|---|---|---|---|---|")
        for i, r in enumerate(passed, 1):
            meta = first_meta(r)
            inst = r.get("install") or {}
            tt = r.get("tests_total", 0)
            tp = r.get("tests_passed", 0)
            rr = "%.0f%%" % (100.0 * tp / tt) if tt else "—"
            stem = r.get("_file_stem", r.get("name", "?"))
            name = r.get("name", stem)
            L.append("| %d | %s | %s | %s | %ss | %s | %s | %s |" % (
                i, name, meta.get("version", "—"), meta.get("arch", "—"),
                inst.get("duration", "—"), str(tt), rr, report_link(stem)))
        L.append("")

    # conclusion
    L.append("## 八、结论与建议")
    L.append("")
    L.append("### 总体结论")
    L.append("")
    L.append("- 本次共验证 **%d** 个 RPM 包 (仓库总包数 %d, 跳过 %d: 源码包 %d, 调试包 %d, 核心系统类库 %d), 在 %s aarch64 上:" % (n, n_total, n_skip, len(skip_source), len(skip_debug), len(skip_system), TARGET_OS["name"]))
    L.append("  - ✅ **完全兼容**: %d 个 (%.1f%%) — 安装成功且功能测试全部通过" % (n_pass, 100.0 * n_pass / n_effective if n_effective else 0))
    L.append("  - ❌ **不兼容 (安装失败)**: %d 个 (%.1f%%) — 依赖缺失/冲突/架构不兼容等" % (n_fail, 100.0 * n_fail / n_effective if n_effective else 0))
    if n_timeout:
        L.append("  - ⏱️ **验证超时**: %d 个 (%.1f%%) — 大体积包, 需单独验证" % (n_timeout, 100.0 * n_timeout / n_effective if n_effective else 0))
    if n_dl_fail:
        L.append("  - 📥 **下载失败**: %d 个 (%.1f%%) — 远程仓库可能不存在该包" % (n_dl_fail, 100.0 * n_dl_fail / n_effective if n_effective else 0))
    if n_corrupt:
        L.append("  - 🧨 **包损坏**: %d 个 (%.1f%%) — RPM 完整性校验失败 (rpm -K digest 不通过), 文件损坏/被篡改" % (n_corrupt, 100.0 * n_corrupt / n_effective if n_effective else 0))
    if n_disk_full:
        L.append("  - 💾 **磁盘空间不足**: %d 个 (%.1f%%) — 验证目标空间不足, 清理后重试" % (n_disk_full, 100.0 * n_disk_full / n_effective if n_effective else 0))
    L.append("")
    L.append("### 失败原因总结")
    L.append("")
    L.append("安装失败的 %d 个包主要原因:" % n_fail)
    if fail_cats:
        for cat in sorted(fail_cats.keys(), key=lambda k: -len(fail_cats[k])):
            cnt = len(fail_cats[cat])
            L.append("- **%s**: %d 个 — %s" % (cat, cnt, _cat_description(cat)))
    L.append("")
    L.append("### 建议")
    L.append("")
    if failed:
        if fail_cats.get("依赖缺失"):
            observed_deps = []
            for r in fail_cats["依赖缺失"]:
                for dep in _missing_deps(r):
                    if dep not in observed_deps:
                        observed_deps.append(dep)
            if observed_deps:
                L.append("- **依赖缺失**：本次失败输出中实际缺失的依赖为 %s。请检查目标系统配置的 DNF 仓库是否提供这些 capability/版本；若目标仓库不提供，评估补齐匹配依赖或重建/升级对应 RPM。" % ", ".join("`%s`" % dep for dep in observed_deps[:10]))
            else:
                L.append("- **依赖缺失**：检查对应逐包报告中的 DNF 安装输出，确认实际缺失的依赖及版本约束，再决定补充目标仓库或重建/升级 RPM。")
        suggestion_by_category = {
            "安装超时": "检查目标仓库响应、网络和安装耗时；必要时在网络稳定后重试。",
            "文件冲突": "根据冲突文件及提供该文件的已安装 RPM 判断包归属，确认版本策略后再处理，不要盲目覆盖系统文件。",
            "已安装(版本冲突)": "核对目标机已安装包的 NEVRA 与待测 RPM；在隔离目标上确认升级/降级策略后重试。",
            "架构不兼容": "核对 RPM 架构与验证目标架构，使用匹配架构的构建产物重新验证。",
            "脚本执行失败": "检查逐包报告中的 PREIN/POSTIN 等 scriptlet 输出及目标系统条件，确认脚本失败是否由环境差异导致。",
            "磁盘空间不足": "释放验证目标磁盘空间后重新执行验证。",
            "其他": "查看逐包报告中的完整 DNF 输出，根据实际错误进一步定位；当前日志未匹配到已知失败类型。",
        }
        for cat in sorted(fail_cats, key=lambda key: -len(fail_cats[key])):
            if cat == "依赖缺失":
                continue
            L.append("- **%s**：%s" % (cat, suggestion_by_category.get(cat, "查看对应逐包报告，按实际错误信息处理。")))
    else:
        L.append("- 本次没有安装失败项，无需针对安装失败采取额外处理。")
    if skipped:
        L.append("- **跳过项**：源码包和调试包未执行安装验证；如需覆盖这类包，请为其准备适用的构建或调试验证流程。")
    L.append("- 逐包报告包含 RPM 元数据、依赖、安装输出和功能用例详情；成功安装的包会保留在验证目标上。")
    L.append("")
    L.append("---")
    L.append("")
    L.append("*全部逐包报告保存在 `%s` 目录下。由 `scripts/gen_summary.py` 生成。*" % REPORTS_DIR)
    return "\n".join(L)


def _cat_description(cat):
    descs = {
        "依赖缺失": "安装输出指出目标系统仓库未能满足 RPM 声明的依赖或版本约束",
        "安装超时": "安装过程中 dnf 解析或下载依赖超时",
        "架构不兼容": "包的架构要求与目标系统不匹配",
        "文件冲突": "与已安装包的文件存在冲突",
        "已安装(版本冲突)": "系统已安装更高/低版本, 无法降级/升级",
        "脚本执行失败": "PREIN/POSTIN 脚本执行失败",
        "磁盘空间不足": "VM 磁盘空间不足",
        "其他": "未分类的安装错误",
    }
    return descs.get(cat, "")


def main():
    global REPORTS_DIR, PACKAGES_JSON, OUT_PATH
    # --dir <目录>: 汇总指定历史时间戳目录 (相对工作目录或绝对路径)
    run_dir = None
    for i, a in enumerate(sys.argv[1:]):
        if a == "--dir" and i + 1 < len(sys.argv[1:]):
            run_dir = sys.argv[2 + i]
        elif a.startswith("--dir="):
            run_dir = a.split("=", 1)[1]
    if run_dir:
        REPORTS_DIR = vm_config.resolve_reports_dir(run_dir=run_dir)
        PACKAGES_JSON = os.path.join(REPORTS_DIR, "packages.json")
        OUT_PATH = os.path.join(REPORTS_DIR, "report_summary.md")
    # --out <文件|目录>: 汇总报告输出位置 (默认与逐包报告同目录)
    for i, a in enumerate(sys.argv[1:]):
        if a == "--out" and i + 1 < len(sys.argv[1:]):
            out = sys.argv[2 + i]
        elif a.startswith("--out="):
            out = a.split("=", 1)[1]
        else:
            continue
        if os.path.isdir(out) or out.endswith(os.sep) or out.endswith("/"):
            out = os.path.join(out, "report_summary.md")
        OUT_PATH = os.path.abspath(out)
    rows, env = load_results()
    skipped = load_skipped()
    if not rows and not skipped:
        print("未找到 results_*.json, 请先运行 verify.py all")
        return 1
    text = generate(rows, env, skipped)
    with open(OUT_PATH, "w", encoding="utf-8") as f:
        f.write(text)
    n_pass = sum(1 for r in rows if r.get("overall") == "pass")
    n_fail = sum(1 for r in rows if r.get("overall") == "install_failed")
    n_timeout = sum(1 for r in rows if r.get("overall") == "timeout")
    n_dl = sum(1 for r in rows if r.get("overall") == "download_failed")
    n_corrupt = sum(1 for r in rows if r.get("overall") == "corrupt")
    n_disk = sum(1 for r in rows if r.get("overall") == "disk_full")
    print("已生成 %s" % OUT_PATH)
    print("  验证 %d 包: 通过 %d, 安装失败 %d, 超时 %d, 下载失败 %d, 包损坏 %d, 磁盘不足 %d; 跳过 %d 包"
          % (len(rows), n_pass, n_fail, n_timeout, n_dl, n_corrupt, n_disk, len(skipped)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
