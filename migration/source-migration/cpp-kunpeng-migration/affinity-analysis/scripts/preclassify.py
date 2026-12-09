#!/usr/bin/env python3
"""preclassify.py —— 按结构事实给候选打“提示”，生成 AI 判定工作单。

只做两件事：
1. 读取 collect_arch.py / collect_errno.py 的事实，按纯结构特征给每个候选打 hint；
2. 输出精简的 worklist.md，AI 读工作单而不是整份事实文件。

**不输出 decision / severity / message**（脚本自检，出现即报错）。
每条 hint 附一个“AI 需确认”的问题；决策由 AI 写进 decisions.json，check_done.py 逐条核对。

用法：
  python3 preclassify.py --arch-facts A.json --errno-facts E.json \
      [--build-refs B.json] --out-hints hints.json --out-worklist worklist.md
  python3 preclassify.py ... --compare decisions.json     # 另打印 hint × decision 对照表
"""
import argparse
import json
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

DATA_DIR = Path(__file__).resolve().parent.parent / "assets"
ARM_TOKEN_RE = re.compile(r"aarch64|__arm__|_M_ARM|ARM_ARCH|__ARM_FP|__thumb", re.I)
MS_TOKEN_RE = re.compile(r"_MSC_VER|_M_X64|_M_IX64|_M_AMD64|_M_ARM64|_WIN32|_WIN64|_MSC_FULL_VER")
FORBIDDEN_KEYS = {"decision", "severity", "message", "suggested_decision", "action"}
RULE_OF_KIND = {"file": "PORT-DUALARCH-003", "stub": "PORT-STUB-006", "branch": "PORT-STUB-006",
                "errno": "PORT-ERRNO-008"}


def _squash(s):
    return re.sub(r"\s+", " ", (s or "").strip())


def _load_groups():
    p = DATA_DIR / "errno_groups.json"
    return json.loads(p.read_text(encoding="utf-8"))["groups"] if p.exists() else {}


# ---- PORT-DUALARCH-003：双架构文件的 x86 分支 -------------------------------------------
def hint_file(c, unref):
    x86 = c.get("x86_branches") or []
    arm = c.get("arm_branches") or []
    hints = []
    if not x86:
        hints.append("no-x86-branch")
    with_code = [b for b in x86 if b.get("code_lines")]
    if with_code and all(ARM_TOKEN_RE.search(b.get("cond") or "") for b in with_code):
        hints.append("x86-cond-has-arm-token")
    if with_code and any(MS_TOKEN_RE.search(b.get("cond") or "") for b in with_code):
        hints.append("x86-cond-msvc-token")
    if x86 and not with_code:
        hints.append("x86-branch-no-code")
    if any(b.get("code_lines") and b.get("body_shape") != "directive-only" for b in arm):
        hints.append("arm-has-code")
    elif arm:
        hints.append("arm-directive-only")
    else:
        hints.append("arm-no-branch")
    if c.get("x86_intrinsic_includes"):
        hints.append("x86-intrinsic-include")
    refs = c.get("build_refs") or []
    inc = sum(1 for r in refs if r.get("included"))
    if c.get("file") in unref and not inc:
        hints.append("not-in-build")

    def fmt(b):
        return "L%d %s（%d 行，%s）" % (b.get("line", 0), _squash(b.get("cond"))[:90],
                                     b.get("code_lines", 0), b.get("body_shape"))
    facts = "x86 分支：%s；ARM 分支：%s" % (
        " | ".join(fmt(b) for b in (x86 or arm)[:3]) or "无",
        " | ".join(fmt(b) for b in arm[:3]) or "无")
    if c.get("x86_intrinsic_includes"):
        facts += "；x86 头文件：%s" % c["x86_intrinsic_includes"][:3]
    facts += "；构建引用 %d 处（判定为编入 %d 处）%s" % (len(refs), inc, "，文件未被引用" if "not-in-build" in hints else "")
    if with_code and ARM_TOKEN_RE.search(with_code[0].get("cond") or ""):
        q = "条件里同时出现 x86 与 ARM 宏：被标出的分支是不是 x86-only 代码？"
    elif "x86-cond-msvc-token" in hints:
        q = "x86 分支是否只在 MSVC 下编译（核对条件的嵌套关系）？"
    elif "no-x86-branch" in hints:
        q = "文件没有 x86 分支，候选来自哪个取反帧？#else 里是否为通用实现？"
    elif "arm-has-code" in hints:
        q = "ARM 分支是否为真实实现（而非占位）？x86 分支是否被 ARM 构建编入？"
    else:
        q = "文件没有 ARM 实现：在 aarch64 上会编译失败吗？构建文件是否无条件编入？"
    return hints, facts, q


# ---- PORT-STUB-006：占位实现 ---------------------------------------------------------
def hint_stub(c):
    hints = ["shape:" + (c.get("body_shape") or "unknown")]
    words = sorted({w for m in (c.get("markers") or []) for w in (m.get("arch_words") or [])})
    if words:
        hints.append("marker-arch-word:" + "/".join(words))
    else:
        hints.append("marker-no-arch-word")
    if c.get("markers"):
        hints.append("has-marker")
    else:
        hints.append("no-marker")
    enc = c.get("enclosing_branch") or {}
    if enc:
        cond = enc.get("frame_cond") or ""
        hints.append("enclosing-has-arch-token" if ARM_TOKEN_RE.search(cond) else "enclosing-no-arch-token")
        hints.append("else-side-of-enclosing" if enc.get("kind") == "else" else "then-side-of-enclosing")
    else:
        hints.append("no-enclosing-branch")
    facts = "函数体 %s，return %s，%d 条语句；标记 %s；外层条件 %s" % (
        c.get("body_shape"), c.get("returns") or [], c.get("stmt_count", 0),
        [(m.get("line"), m.get("marker")) for m in (c.get("markers") or [])][:4] or "无",
        _squash((enc.get("frame_cond") or "无"))[:110])
    q = ("函数为空或只返回常量：这是 ARM 迁移留下的占位，还是特性/平台关闭时的既定行为？"
         "标记没有架构词，需要结合调用方判断是否原有功能缺失。")
    return hints, facts, q


def hint_branch(c):
    hints = ["shape:" + (c.get("body_shape") or "unknown")]
    if c.get("error_directives"):
        hints.append("has-error-directive")
    words = sorted({w for m in (c.get("markers") or []) for w in (m.get("arch_words") or [])})
    if words:
        hints.append("marker-arch-word:" + "/".join(words))
    sib = [(s.get("kind"), s.get("arch"), _squash(s.get("cond"))[:60]) for s in (c.get("siblings") or [])]
    facts = "条件 %s（L%d，%d 行代码）；同帧分支 %s" % (
        _squash(c.get("cond"))[:110], c.get("line", 0), c.get("code_lines", 0), sib or "无")
    q = "ARM 条件分支为空：是漏实现，还是该平台不需要任何代码（只含预处理指令/已有 #error 保护）？"
    return hints, facts, q


# ---- PORT-ERRNO-008：errno / 返回值单一假设 -------------------------------------------
AGAIN = {"EAGAIN", "EWOULDBLOCK"}
RV_CMP_RE = re.compile(r"([A-Za-z_]\w*)\s*(==|!=)\s*(-?E[A-Z][A-Z0-9_]+)\b")


def _symbol_class(symbols, groups):
    s = set(symbols)
    if not s:
        return None
    if s <= AGAIN:
        return "again-only"
    if len(s) == 1:
        e = next(iter(s))
        g = [g for g, m in groups.items() if e in m]
        return "ungrouped-single:%s" % e if not g else "group-single:%s" % g[0]
    g = [g for g, m in groups.items() if s <= set(m)]
    if g:
        return "group-complete:%s" % g[0]
    return "multi:" + "/".join(sorted(s))


def hint_errno(c, groups):
    sites = c.get("sites") or []
    en = [s for s in sites if s.get("errno_in_cond")]
    rv = [s for s in sites if s.get("errnos") and not s.get("errno_in_cond")]
    hints = set()
    for s in en:
        cls = _symbol_class(s.get("errnos"), groups)
        hints.add("cond:%s" % cls if cls else "cond:helper-only")
    for s in rv:
        ops = RV_CMP_RE.findall(s.get("cond") or "")
        for var, op, e in ops:
            hints.add("rv:%s:%s" % ("exclude" if op == "!=" else "match", e.lstrip("-")))
        if not ops:
            hints.add("rv:other:" + "/".join(s.get("errnos")))
    if en and rv:
        hints.add("mixed-cond-and-rv")
    eq_minus1 = [s["line"] for s in sites
                 if any(x.get("op") == "==" and x.get("value") == "-1" for x in (s.get("num_cmps") or []))]
    if eq_minus1:
        hints.add("rc-eq-minus-1")
    sw = c.get("switches") or []
    for s in sw:
        cls = _symbol_class(s.get("errnos"), groups)
        hints.add("switch:%s%s" % (cls or "no-errno", "" if s.get("has_default") else "/no-default"))
    hints = sorted(hints)
    facts = "errno 判断 %s；返回值 -E* 比较 %s" % (
        " | ".join("L%d %s" % (s["line"], _squash(s["cond"])[:100]) for s in en[:4]) or "无",
        " | ".join("L%d %s" % (s["line"], _squash(s["cond"])[:100]) for s in rv[:4]) or "无")
    if eq_minus1:
        facts += "；`== -1` 出现在 L%s" % ",".join(str(x) for x in eq_minus1[:4])
    q = ("只认一种 errno：有没有语义相近、换了内核/文件系统后会返回的其它值？"
         "现有的 else/其它分支是不是通用兜底？")
    return hints, facts, q


def build(arch, errn, refs):
    groups = _load_groups()
    unref = set((refs or {}).get("referenced_files") and [] or (arch.get("unreferenced_files") or []))
    items = {}
    for c in arch.get("candidates") or []:
        kind = c.get("kind")
        if kind == "file":
            hints, facts, q = hint_file(c, unref)
        elif kind == "branch":
            hints, facts, q = hint_branch(c)
        else:
            hints, facts, q = hint_stub(c)
        items[c["id"]] = {"rule": RULE_OF_KIND[kind], "hint": hints, "facts": facts, "question": q}
    for c in errn.get("candidates") or []:
        hints, facts, q = hint_errno(c, groups)
        items[c["id"]] = {"rule": RULE_OF_KIND["errno"], "hint": hints, "facts": facts, "question": q}
    return items


def _selfcheck(items):
    bad = set()
    for v in items.values():
        bad |= FORBIDDEN_KEYS & set(v.keys())
    if bad:
        raise SystemExit("preclassify 输出里出现了决策字段，违反“脚本不出决策”: %s" % sorted(bad))


def worklist(items):
    by = defaultdict(list)
    for cid, v in items.items():
        by[(v["rule"], " + ".join(v["hint"]))].append(cid)
    out = ["# 架构适配判定工作单（脚本预分类，只给提示，不含决策）", "",
           "- 候选总数：%d" % len(items),
           "- 每条都需要 AI 写 decision / severity / message / note；check_done.py 逐条核对。",
           "- 需要看源码时按 `文件:行号` 限行读取，不要整树扫描。", "",
           "## 提示汇总", "", "| 规则 | 提示 | 条数 |", "|---|---|---|"]
    for (rule, hint), ids in sorted(by.items(), key=lambda kv: (-len(kv[1]), kv[0])):
        out.append("| %s | `%s` | %d |" % (rule, hint, len(ids)))
    for (rule, hint), ids in sorted(by.items(), key=lambda kv: (kv[0][0], -len(kv[1]))):
        v0 = items[ids[0]]
        out += ["", "## %s · `%s`（%d 条）" % (rule, hint, len(ids)), "",
                "AI 需确认：%s" % v0["question"], ""]
        for cid in ids:
            v = items[cid]
            out.append("- `%s`　%s" % (cid, v["facts"]))
    return "\n".join(out) + "\n"


def compare(items, decisions):
    dec = {}
    doc = json.loads(Path(decisions).read_text(encoding="utf-8"))
    for d in (doc.get("items") if isinstance(doc, dict) else doc):
        dec[d["id"]] = d
    table = defaultdict(Counter)
    for cid, v in items.items():
        if cid in dec:
            table[(v["rule"], " + ".join(v["hint"]))][dec[cid]["decision"]] += 1
    lines = ["hint × decision 对照（%d/%d 条已判定）" % (len(set(items) & set(dec)), len(items))]
    for key, cnt in sorted(table.items(), key=lambda kv: (-sum(kv[1].values()), kv[0])):
        lines.append("  %-22s %-70s %s" % (key[0][5:], key[1][:70], dict(cnt)))
    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser(description="按结构事实给候选打提示，生成 AI 判定工作单（不出决策）")
    ap.add_argument("--arch-facts", required=True)
    ap.add_argument("--errno-facts", required=True)
    ap.add_argument("--build-refs")
    ap.add_argument("--out-hints")
    ap.add_argument("--out-worklist")
    ap.add_argument("--compare", help="decisions.json：打印 hint × decision 对照表")
    a = ap.parse_args()

    def load(p):
        return json.loads(Path(p).read_text(encoding="utf-8")) if p and Path(p).exists() else {}
    arch, errn, refs = load(a.arch_facts), load(a.errno_facts), load(a.build_refs)
    items = build(arch, errn, refs)
    _selfcheck(items)
    doc = {"_doc": "preclassify.py 输出：结构提示，不含决策。decision 由 AI 写入 decisions.json。",
           "items": items}
    wl = worklist(items)
    src_bytes = sum(Path(p).stat().st_size for p in (a.arch_facts, a.errno_facts, a.build_refs) if p and Path(p).exists())
    print(json.dumps({"items": len(items), "hint_classes": len({(v["rule"], " + ".join(v["hint"])) for v in items.values()}),
                      "facts_bytes": src_bytes, "worklist_bytes": len(wl.encode("utf-8")),
                      "ratio": round(len(wl.encode("utf-8")) / float(src_bytes), 4) if src_bytes else None,
                      "execution_status": "ok"}, ensure_ascii=False))
    if a.out_hints:
        Path(a.out_hints).write_text(json.dumps(doc, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    if a.out_worklist:
        Path(a.out_worklist).write_text(wl, encoding="utf-8")
    if a.compare:
        print(compare(items, a.compare))
    return 0


if __name__ == "__main__":
    sys.exit(main())
