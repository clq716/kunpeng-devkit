#!/usr/bin/env python3
"""抓取源 OS 仓库的全部 RPM 列表, 去重到
"每个 (包名, 架构) 取最新版本", 并标注是否跳过, 输出 packages.json。

镜像源 URL 从 assets/vm_config.yaml 的 source.mirror_base / mirror_base 读取,
支持 openEuler 等任意 RPM 仓库。

用法:
  python3 fetch_packages.py                 # 抓取+去重, 写 packages.json
  python3 fetch_packages.py --all-versions  # 不去重, 保留每个 RPM 文件
  python3 fetch_packages.py --subdir gcc-toolset-12/   # 只抓某子目录
  python3 fetch_packages.py --range 1:50    # 全量抓取, 记录范围信息到 packages.json
输出: <工作目录>/reports_YYYYMMDD_HHMM/packages.json (时间戳目录, 精确到分;
      本次抓取新建一个时间戳目录, 后续 verify_all / gen_summary 复用同一目录;
      可通过 OE_REPORTS_DIR 覆盖输出目录)

--range N:M 说明:
  全量抓取仓库清单, 但在 packages.json 中记录 range 信息,
  供编排器 (verify_all.py 等) 在构建验证计划时截取第 N 到第 M 个软件包
  (按 name 排序, 1-indexed, 含两端), 再经过跳过规则和依赖拓扑排序。
  即使最终计划中包的个数可能超过 M-N+1 个 (因分组/依赖展开)。
  示例: --range 1:50  前 50 个; --range 50:100  第 50 到 100 个。
"""
import datetime
import json
import os
import re
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import vm_exec
import vm_config  # vm_config.yaml 配置加载
import test_registry as reg
import report_dir  # 时间戳报告目录 (reports_YYYYMMDD_HHMM/)

REPORTS_DIR = report_dir.resolve(force_new=True)
MIRROR_BASE = vm_config.mirror_base()

REMOTE_FETCH_SH = r'''#!/bin/bash
# 加载 /etc/profile 以获得代理配置 (非交互 shell 默认不加载)
[ -f /etc/profile ] && . /etc/profile >/dev/null 2>&1
B=''' + repr(MIRROR_BASE) + r'''
links() { curl -s --connect-timeout 15 "$1" | grep -oE 'href="[^"]+"' | sed 's/href="//;s/"$//'; }
for e in $(links "$B"); do
  case "$e" in
    __MACOSX/) ;;
    */) for f in $(links "$B$e"); do case "$f" in *.rpm) echo "$e$f";; esac; done ;;
    *.rpm) echo "$e" ;;
  esac
done
'''


def _parse_nevra(filename):
    """从文件名近似解析 (name, version, release, arch)。

    策略: 去掉 .<arch>.rpm 后, 按从右起第 1/2 个 '-' 切出 release/version,
    剩余为 name。对含数字的包名(如 gcc-toolset-12-binutils)也成立, 因为
    version 段一定以数字开头且位于 name 之后。
    """
    m = re.match(r"^(.+)\.(aarch64|noarch|x86_64)\.rpm$", filename)
    if not m:
        return None
    stem, arch = m.group(1), m.group(2)
    parts = stem.split("-")
    if len(parts) < 3:
        return (stem, "", "", arch)
    release = parts[-1]
    version = parts[-2]
    name = "-".join(parts[:-2])
    # 校验 version 像版本号(首位为数字), 否则回退: name=stem, 无版本
    if not re.match(r"^[0-9]", version):
        return (stem, "", "", arch)
    return (name, version, release, arch)


def _vtokens(s):
    return [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", s or "") if t != ""]


def _vkey(version, release):
    return (_vtokens(version), _vtokens(release))


def fetch_file_list(subdir_filter=None):
    """在验证目标 (本机 VM 或远端服务器) 上执行抓取脚本,
    返回 ['file.rpm', 'subdir/file.rpm', ...]。"""
    with tempfile.NamedTemporaryFile("w", suffix=".sh", delete=False) as f:
        f.write(REMOTE_FETCH_SH)
        local = f.name
    try:
        vm_exec.ensure_key_auth()
        remote = "/tmp/oe_fetch_list.sh"
        vm_exec.scp_put(local, remote)
        code, out = vm_exec.run_capture("bash %s" % remote, deadline=120)
    finally:
        os.unlink(local)
    files = [ln.strip() for ln in out.splitlines() if ln.strip()]
    if subdir_filter:
        files = [f for f in files if f.startswith(subdir_filter)]
    return files


def _parse_range(argv):
    """解析 --range N:M 参数, 返回 (start, end) (1-indexed, 含两端), 未指定则 (None, None)。

    支持格式: --range 1:50  或  --range=1:50
    """
    i = 0
    while i < len(argv):
        a = argv[i]
        val = None
        if a.startswith("--range="):
            val = a.split("=", 1)[1]
        elif a == "--range":
            if i + 1 < len(argv):
                val = argv[i + 1]
        if val is not None:
            try:
                parts = val.split(":")
                if len(parts) == 2:
                    s, e = int(parts[0]), int(parts[1])
                    if s >= 1 and e >= s:
                        return s, e
            except (ValueError, IndexError):
                pass
            print("[range] 警告: --range 格式应为 N:M (如 1:50), 忽略")
        i += 1
    return None, None


def main():
    os.makedirs(REPORTS_DIR, exist_ok=True)
    all_versions = "--all-versions" in sys.argv
    subdir_filter = None
    range_start, range_end = _parse_range(sys.argv)
    for a in sys.argv[1:]:
        if a.startswith("--subdir="):
            subdir_filter = a.split("=", 1)[1]

    print("[fetch] 在验证目标 (本机 VM 或远端服务器) 上抓取仓库目录列表 ...")
    if not vm_exec.target_ready():
        print("[fetch] 验证目标未就绪, 终止。")
        return 1
    files = fetch_file_list(subdir_filter)
    print("[fetch] 共抓到 %d 个 .rpm 文件" % len(files))

    # 解析 + 分类
    parsed = []
    skip_debug = skip_sys = 0
    for path in files:
        fname = path.split("/")[-1]
        name, version, release, arch = _parse_nevra(fname) or (fname, "", "", "")
        skip, reason = reg.should_skip(name, fname)
        if skip:
            if reason == reg.SKIP_REASON_DEBUG:
                skip_debug += 1
            else:
                skip_sys += 1
        parsed.append({
            "name": name, "version": version, "release": release, "arch": arch,
            "file": path, "subdir": path.rsplit("/", 1)[0] if "/" in path else "",
            "skip": skip, "skip_reason": reason,
        })

    # 去重: 每个 (name, arch) 取 version+release 最大者 (跳过项也一并去重)
    by_key = {}
    for p in parsed:
        key = (p["name"], p["arch"])
        if key not in by_key or _vkey(p["version"], p["release"]) >= _vkey(by_key[key]["version"], by_key[key]["release"]):
            # 同分时取更长的 release 串以稳定
            if key in by_key and _vkey(p["version"], p["release"]) == _vkey(by_key[key]["version"], by_key[key]["release"]):
                if len(p["release"]) <= len(by_key[key]["release"]):
                    continue
            by_key[key] = p
    pkgs = list(by_key.values())
    # 保持按 name 排序
    pkgs.sort(key=lambda p: (p["name"], p["arch"]))

    to_test = [p for p in pkgs if not p["skip"]]
    print("[fetch] 去重后唯一包: %d (待测 %d, 跳过-调试/源码 %d, 跳过-核心系统 %d)"
          % (len(pkgs), len(to_test), skip_debug, skip_sys))

    out = {
        "mirror_base": MIRROR_BASE,
        "fetched_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "total_files": len(files),
        "unique_packages": len(pkgs),
        "to_test": len(to_test),
        "all_versions": all_versions,
        "packages": parsed if all_versions else pkgs,
    }
    if range_start is not None and range_end is not None:
        out["range"] = {"start": range_start, "end": range_end}
        print("[range] 已记录范围 %d:%d 到 packages.json (编排器将截取第 %d 到第 %d 个软件包)"
              % (range_start, range_end, range_start, range_end))
    path = os.path.join(REPORTS_DIR, "packages.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)
    print("[fetch] 已写出 %s" % path)
    # 打印前若干待测包名预览
    print("[fetch] 待测包预览(前20): %s" % ", ".join(p["name"] for p in to_test[:20]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
