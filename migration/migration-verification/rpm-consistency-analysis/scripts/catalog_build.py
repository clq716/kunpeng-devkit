#!/usr/bin/env python3
"""本地(非 VM)构建源 OS 仓库全量 RPM 元数据目录。

镜像源 URL 从 assets/vm_config.yaml 的 source.mirror_base / mirror_base 读取,
支持 openEuler 等任意 RPM 仓库。

利用本机已安装的 rpm 客户端支持对 HTTP URL 直接做 range 查询的特性
(`rpm -qp --qf ... <url>` 无需整包下载即可读取 RPM Header), 并行抓取:
  - NAME/VERSION/RELEASE/ARCH/SUMMARY/LICENSE/URL/SOURCERPM/SIZE
  - 依赖 (Requires, 已过滤 rpmlib/config/rtld/libc/ld-linux)
  - 文件列表 (rpm -qlp)

输出: catalog.json (list of dict, 一条/RPM 文件)。

用法:
  python3 catalog_build.py <rpm_list_file> <output_json> [--workers N]
"""
import argparse
import concurrent.futures as cf
import json
import os
import re
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import vm_config  # vm_config.yaml 配置加载

MIRROR_BASE = vm_config.mirror_base()

QF = (
    "Name:%{NAME}\\n"
    "Version:%{VERSION}\\n"
    "Release:%{RELEASE}\\n"
    "Arch:%{ARCH}\\n"
    "Summary:%{SUMMARY}\\n"
    "License:%{LICENSE}\\n"
    "Url:%{URL}\\n"
    "SourceRpm:%{SOURCERPM}\\n"
    "Size:%{SIZE}\\n"
)


def _run(cmd, timeout=40):
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return p.returncode, p.stdout, p.stderr
    except subprocess.TimeoutExpired:
        return 124, "", "timeout"
    except Exception as e:
        return 1, "", str(e)


def fetch_one(fname, retries=2):
    url = MIRROR_BASE + fname
    rec = {"file": fname, "url": url, "ok": False}
    last_err = ""
    for attempt in range(retries + 1):
        code, out, err = _run(["rpm", "-qp", "--qf", QF, url], timeout=40)
        if code == 0 and out.strip():
            fields = {}
            for line in out.splitlines():
                if ":" in line:
                    k, v = line.split(":", 1)
                    fields[k.strip().lower()] = v.strip()
            rec.update(fields)
            rec["ok"] = True
            break
        last_err = err.strip()[-300:]
        time.sleep(0.5)
    if not rec["ok"]:
        rec["error"] = last_err
        return rec

    # requires (best-effort, short timeout, filtered)
    code, out, err = _run(
        ["bash", "-c",
         "rpm -qpR --requires '%s' 2>/dev/null | grep -vE '^(rpmlib|config|rtld|libc\\.so|ld-linux|/ld-linux)' | awk '!seen[$0]++'" % url],
        timeout=40,
    )
    rec["requires"] = [ln.strip() for ln in out.splitlines() if ln.strip()][:40]

    # file list (best-effort)
    code, out, err = _run(["rpm", "-qlp", url], timeout=40)
    files = [ln.strip() for ln in out.splitlines() if ln.strip() and not ln.startswith("(contains no files)")]
    rec["files"] = files[:500]
    return rec


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("list_file")
    ap.add_argument("out_json")
    ap.add_argument("--workers", type=int, default=24)
    args = ap.parse_args()

    names = [l.strip() for l in open(args.list_file) if l.strip()]
    print("Fetching metadata for %d rpm files with %d workers..." % (len(names), args.workers))
    results = []
    done = 0
    t0 = time.time()
    with cf.ThreadPoolExecutor(max_workers=args.workers) as ex:
        futs = {ex.submit(fetch_one, n): n for n in names}
        for fut in cf.as_completed(futs):
            r = fut.result()
            results.append(r)
            done += 1
            if done % 25 == 0 or done == len(names):
                print("  [%d/%d] elapsed=%.1fs last=%s ok=%s" % (
                    done, len(names), time.time() - t0, r.get("file"), r.get("ok")))

    # keep stable order matching input list
    order = {n: i for i, n in enumerate(names)}
    results.sort(key=lambda r: order.get(r["file"], 0))

    n_ok = sum(1 for r in results if r.get("ok"))
    print("Done: %d/%d fetched OK in %.1fs" % (n_ok, len(names), time.time() - t0))
    with open(args.out_json, "w", encoding="utf-8") as f:
        json.dump(results, f, ensure_ascii=False, indent=2)
    print("Wrote", args.out_json)


if __name__ == "__main__":
    sys.exit(main())
