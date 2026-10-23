#!/usr/bin/env python3
"""报告目录解析 (时间戳目录, 精确到分)。

让 fetch → verify → gen_summary 整条流水线写入/读取同一个时间戳目录
`reports_YYYYMMDD_HHMM/` (精确到分, 用于区分不同批次的结果), 数据文件
(packages.json/catalog.json) 与逐包报告、结果 JSON 一起放进去。

优先级 (从高到低):
  1. 环境变量 OE_REPORTS_DIR 显式覆盖 (绝对或相对路径, 保持原语义);
  2. 工作目录下的会话标记文件 (由本模块自动维护) 指向的目录 —— 复用同一会话;
  3. 新建 `reports_YYYYMMDD_HHMM/` 并写入会话标记 (精确到分)。

用法 (脚本内):
  import report_dir
  REPORTS_DIR = report_dir.resolve()                 # 复用会话 / 新建
  REPORTS_DIR = report_dir.resolve(force_new=True)   # 强制新会话 (fetch 用)
  REPORTS_DIR = report_dir.resolve(run_dir=args.dir) # 指定历史目录 (gen_summary 用)

注意: 会话标记文件放工作目录, 不含时间戳, 保证跨脚本复用同一个目录;
      OE_REPORTS_DIR 显式指定时不读写标记文件。
"""
import datetime
import glob
import os
import re

MARK_FILE = ".oe_report_run"  # 工作目录下的会话标记 (内容: 目录名)


def _mark_path(workdir):
    return os.path.join(workdir, MARK_FILE)


def _read_mark(workdir):
    """读取会话标记指向的目录, 不存在/为空则返回 None。"""
    try:
        with open(_mark_path(workdir), "r", encoding="utf-8") as f:
            d = f.read().strip()
        return d or None
    except Exception:
        return None


def _write_mark(workdir, dirname):
    with open(_mark_path(workdir), "w", encoding="utf-8") as f:
        f.write(dirname)


def _stamp():
    return datetime.datetime.now().strftime("%Y%m%d_%H%M")


def _candidate_dir(workdir, stamp):
    return os.path.join(workdir, "reports_%s" % stamp)


def _fresh_dir(workdir, stamp):
    """新建一个不重复的时间戳目录; 同一分钟内已存在则追加 _2/_3… 后缀。"""
    base = _candidate_dir(workdir, stamp)
    if not os.path.isdir(base):
        os.makedirs(base, exist_ok=True)
        return base
    i = 2
    while True:
        d = os.path.join(workdir, "reports_%s_%d" % (stamp, i))
        if not os.path.isdir(d):
            os.makedirs(d, exist_ok=True)
            return d
        i += 1


_DIR_RE = re.compile(r"^reports_[0-9]{8}_[0-9]{4}(?:_[0-9]+)?$")


def previous_run_dir(workdir=None):
    """返回最近一次时间戳目录 (reports_YYYYMMDD_HHMM 或带 _N 后缀, 取最新), 无则 None。"""
    workdir = workdir or os.getcwd()
    cands = sorted(d for d in glob.glob(os.path.join(workdir, "reports_*"))
                   if os.path.isdir(d) and _DIR_RE.match(os.path.basename(d)))
    return cands[-1] if cands else None


def resolve(force_new=False, run_dir=None, workdir=None):
    """返回本次写入/读取的报告目录。

    force_new=True : 忽略会话标记, 新建 `reports_<当前时间戳>/` 并更新标记
                     (fetch_packages 在抓取新清单时用)。
    run_dir 不为空 : 直接使用指定目录 (gen_summary 汇总历史目录时用), 不写标记。
    OE_REPORTS_DIR 已设置 : 直接返回该路径, 不读写标记 (保持原覆盖语义)。
    """
    workdir = workdir or os.getcwd()
    if os.environ.get("OE_REPORTS_DIR"):
        return os.environ["OE_REPORTS_DIR"]

    if run_dir:
        return os.path.abspath(os.path.join(workdir, run_dir)) \
            if not os.path.isabs(run_dir) else run_dir

    if not force_new:
        marked = _read_mark(workdir)
        if marked and os.path.isdir(os.path.join(workdir, marked)):
            return os.path.join(workdir, marked)

    d = _fresh_dir(workdir, _stamp())
    _write_mark(workdir, os.path.basename(d))
    return d
