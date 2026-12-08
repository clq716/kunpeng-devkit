#!/usr/bin/env bash
# Affinity Analyze 自检：可在任意装有 gcc / g++ / python3 的 Linux 上运行，不需要目标机。
#
# 校验内容：
#   1. 全部夹具能通过编译（语法检查）；方案 B 夹具额外编译并运行自检
#   2. collect_candidates.sh 对每个夹具给出的候选分级与 expected.json 一致
#   3. affinity_report.py 接受 report-samples/valid 下的样例、拒绝 invalid 下的样例
#   4. 若装有 python3 的 jsonschema 模块，再用 affinity-report-schema.json 校验同一批样例
#
# 不校验：语义判定（confirmed / suspect / excluded）本身——那一步由执行分析的 agent 完成，
#         分析完成后把实际结果与 expected.json 的 verdicts 逐条比对。
#
# 用法：verify_fixtures.sh            退出码 0 = 全部通过；1 = 有失败项

set -u
HERE=$(cd "$(dirname "$0")" && pwd)
MOD=$(cd "$HERE/.." && pwd)
FX="$MOD/assets/test-fixtures"
TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT
FAIL=0
pass() { printf 'PASS  %s\n' "$1"; }
fail() { printf 'FAIL  %s\n' "$1"; FAIL=1; }

echo "== 1. 夹具编译 =="
for f in "$FX"/r1/*.c "$FX"/r3/*.c "$FX"/target-demos/*.c; do
  if gcc -std=gnu11 -Wall -Wextra -Wno-address-of-packed-member -fsyntax-only "$f" 2> "$TMP/cc.log"; then
    pass "compile $(basename "$f")"
  else
    fail "compile $(basename "$f")"; sed 's/^/      /' "$TMP/cc.log"
  fi
done

for f in "$FX"/r2/*.cpp "$FX"/r3/*.cpp; do
  if g++ -std=c++17 -Wall -Wextra -Wno-interference-size -fsyntax-only "$f" 2> "$TMP/cc.log"; then
    pass "compile $(basename "$f")"
  else
    fail "compile $(basename "$f")"; sed 's/^/      /' "$TMP/cc.log"
  fi
done
if gcc -std=gnu11 -Wall -Wextra -DAA_SELFTEST -pthread "$FX/r3/r3_tc05_fix_b_wire_runtime.c" -o "$TMP/tc05" 2> "$TMP/cc.log" \
   && "$TMP/tc05"; then
  pass "run     r3_tc05 方案 B 自检（布局、双向转换、CAS 语义、并发计数）"
else
  fail "run     r3_tc05 方案 B 自检"; sed 's/^/      /' "$TMP/cc.log"
fi
if gcc -std=gnu11 -Wall -Wextra -DAA_SELFTEST "$FX/r1/r1_tc08_fixed_reference.c" -o "$TMP/tc08" 2> "$TMP/cc.log" \
   && "$TMP/tc08"; then
  pass "run     r1_tc08 页大小参考实现自检（4096、65536、查询失败、非法值、溢出）"
else
  fail "run     r1_tc08 页大小参考实现自检"; sed 's/^/      /' "$TMP/cc.log"
fi

echo "== 2. 候选分级 =="
for r in r1 r2 r3; do
  if ! bash "$HERE/collect_candidates.sh" "$FX/$r" "$TMP/cand_$r" > "$TMP/cov_$r.json"; then
    fail "collect_candidates.sh $r"
  fi
done
python3 - "$FX/expected.json" "$TMP" <<'PY' || FAIL=1
import json, os, sys
expected, tmp = sys.argv[1], sys.argv[2]
def lines(path):
    return open(path, encoding="utf-8", errors="replace").read().splitlines() if os.path.isfile(path) else []
def files_in(path, tagged=False):
    out = {}
    for ln in lines(path):
        tag = ""
        if tagged:
            tag, _, ln = ln.partition("\t")
        out.setdefault(ln.split(":", 1)[0], set()).add(tag)
    return out
bad = 0
for fx in json.load(open(expected, encoding="utf-8"))["fixtures"]:
    d, name = fx["file"].split("/", 1)
    cand = os.path.join(tmp, "cand_" + d)
    if d == "r1":
        tags = files_in(os.path.join(cand, "candidates_r1.txt"), tagged=True).get(name, set())
        skipped = name in files_in(os.path.join(cand, "r1_p3_skipped.txt"))
        got = "P1" if "P1" in tags else "P2" if "P2" in tags else "P3" if skipped else "none"
    elif d == "r2":
        got = "yes" if name in files_in(os.path.join(cand, "candidates_r2.txt")) else "none"
    else:
        packed = name in files_in(os.path.join(cand, "candidates_r3_packed.txt"))
        atomic = name in files_in(os.path.join(cand, "candidates_r3_atomic.txt"))
        got = "pair" if packed and atomic else "none"
    ok = got == fx["candidate"]
    print("%s  candidate %-9s 期望=%-4s 实际=%s" % ("PASS" if ok else "FAIL", fx["id"], fx["candidate"], got))
    bad += 0 if ok else 1
sys.exit(1 if bad else 0)
PY

echo "== 3. 报告校验脚本 =="
for f in "$FX"/report-samples/valid/*.json; do
  if python3 "$HERE/affinity_report.py" check "$f" > "$TMP/chk.log" 2>&1; then
    pass "script 接受 valid/$(basename "$f")"
  else
    fail "script 应接受 valid/$(basename "$f")"; sed 's/^/      /' "$TMP/chk.log"
  fi
done
for f in "$FX"/report-samples/invalid/*.json; do
  if python3 "$HERE/affinity_report.py" check "$f" > "$TMP/chk.log" 2>&1; then
    fail "script 应拒绝 invalid/$(basename "$f")"
  else
    pass "script 拒绝 invalid/$(basename "$f")"
  fi
done

echo "== 4. JSON Schema =="
python3 - "$MOD/assets/affinity-report-schema.json" "$FX/report-samples" <<'PY' || FAIL=1
import glob, json, os, sys
try:
    from jsonschema import Draft202012Validator
except Exception:
    print("SKIP  未安装 jsonschema 模块，跳过 Schema 校验（脚本校验已覆盖全部约束）")
    sys.exit(0)
schema = json.load(open(sys.argv[1], encoding="utf-8"))
Draft202012Validator.check_schema(schema)
v = Draft202012Validator(schema)
bad = 0
for kind in ("valid", "invalid"):
    for path in sorted(glob.glob(os.path.join(sys.argv[2], kind, "*.json"))):
        name = os.path.basename(path)
        errs = list(v.iter_errors(json.load(open(path, encoding="utf-8"))))
        # 文件名以 script_only_ 开头的样例违反的是汇总计数或交叉引用约束，只能由脚本发现
        expect_reject = kind == "invalid" and not name.startswith("script_only_")
        ok = bool(errs) == expect_reject
        what = "拒绝" if errs else "接受"
        print("%s  schema %s %s/%s" % ("PASS" if ok else "FAIL", what, kind, name))
        bad += 0 if ok else 1
sys.exit(1 if bad else 0)
PY

echo "== 5. Schema 与脚本判定一致性 =="
python3 - "$MOD" <<'PY' || FAIL=1
import glob, json, os, sys
try:
    from jsonschema import Draft202012Validator
except Exception:
    print("SKIP  未安装 jsonschema 模块")
    sys.exit(0)
pkg = sys.argv[1]
sys.path.insert(0, os.path.join(pkg, "scripts"))
import affinity_report
schema = json.load(open(os.path.join(pkg, "assets", "affinity-report-schema.json"), encoding="utf-8"))
v = Draft202012Validator(schema)
bad = 0
for kind in ("valid", "invalid"):
    for path in sorted(glob.glob(os.path.join(pkg, "assets", "test-fixtures", "report-samples", kind, "*.json"))):
        name = os.path.basename(path)
        report = json.load(open(path, encoding="utf-8"))
        schema_ok = v.is_valid(report)
        script_ok = not affinity_report.check(report)
        if kind == "invalid" and name.startswith("script_only_"):
            ok = not script_ok
        else:
            want = kind == "valid"
            ok = schema_ok == want and script_ok == want and schema_ok == script_ok
        print("%s  一致性 %s/%s schema=%s script=%s" % ("PASS" if ok else "FAIL", kind, name, schema_ok, script_ok))
        bad += 0 if ok else 1
sys.exit(1 if bad else 0)
PY

echo "== 6. 方案 B 状态迁移与 summary 退出码 =="
RPT="$HERE/affinity_report.py"
cp "$FX/report-samples/valid/01_completed_before_modification.json" "$TMP/sm.json"
run() {  # $1 = 期望退出码；其余为 affinity_report.py 的参数
  local want=$1; shift
  python3 "$RPT" "$@" > "$TMP/run.log" 2>&1
  local got=$?
  if [ "$got" -eq "$want" ]; then pass "exit=$got  $*"; else fail "期望 exit=$want 实际 exit=$got  $*"; sed 's/^/      /' "$TMP/run.log"; fi
}
run 3 summary "$TMP/does-not-exist.json"
echo '{"schema_version": "1.2"}' > "$TMP/broken.json"
run 1 check "$TMP/broken.json"
# pending 状态下的非法动作
run 1 set "$TMP/sm.json" --id AA-R3-001 --modification-status applied --modified-file src/proto.c
run 1 approve "$TMP/sm.json" --id AA-R1-001          # 非方案 B 不得走批准流程
run 1 approve "$TMP/sm.json" --id AA-R1-003          # not_required 不得批准
run 1 set "$TMP/sm.json" --id AA-R2-001 --modification-status applied --modified-file src/counter.hpp
# 正常迁移：pending -> approved -> not_started
run 0 approve "$TMP/sm.json" --id AA-R3-001 --note "用户 2026-11-16 批准方案 B"
python3 - "$TMP/sm.json" <<'PY' || FAIL=1
import json, sys
f = next(x for x in json.load(open(sys.argv[1], encoding="utf-8"))["findings"] if x["finding_id"] == "AA-R3-001")
want = {"confirmation_status": "approved", "change_authorization": "user_approved",
        "modification_status": "not_started", "auto_modifiable": False}
bad = {k: f.get(k) for k, v in want.items() if f.get(k) != v}
print("%s  approved 后状态 %s" % ("PASS" if not bad else "FAIL", bad or "正确"))
sys.exit(1 if bad else 0)
PY
run 1 approve "$TMP/sm.json" --id AA-R3-001          # 已批准不得重复批准
run 1 reject "$TMP/sm.json" --id AA-R3-001           # 已批准不得改判拒绝
# 批准后可执行，并留下修改记录
run 0 set "$TMP/sm.json" --id AA-R3-001 --modification-status applied \
      --modified-file src/proto.c --modified-file src/proto.h --note "按方案 B 分离线格式结构体"
run 0 set "$TMP/sm.json" --id AA-R3-001 --rescan-status passed
run 0 summary "$TMP/sm.json"
if grep -q '^APPLIED AA-R3-001 ' "$TMP/run.log"; then pass "summary 列出已修改条目"; else fail "summary 未列出已修改条目"; sed 's/^/      /' "$TMP/run.log"; fi
# 拒绝路径：pending -> rejected -> skipped，之后不得执行
cp "$FX/report-samples/valid/01_completed_before_modification.json" "$TMP/sm2.json"
run 0 reject "$TMP/sm2.json" --id AA-R3-001 --note "用户拒绝方案 B"
run 1 set "$TMP/sm2.json" --id AA-R3-001 --modification-status applied --modified-file src/proto.c
# 报告违规时 summary 必须非 0
cp "$FX/report-samples/invalid/script_only_summary_mismatch.json" "$TMP/sm3.json"
run 1 summary "$TMP/sm3.json"

echo "== 7. W4 修复回归 =="
# F1：suspect 条目不得回写目标机 passed/failed 结论（platform_evidence 已提供）。
cp "$FX/report-samples/valid/01_completed_before_modification.json" "$TMP/w4_f1.json"
if python3 "$RPT" set "$TMP/w4_f1.json" --id AA-R1-002 \
      --target-run-status passed --platform-evidence "target regression" > "$TMP/w4_f1.log" 2>&1; then
  fail "W4 F1 suspect target_run_status=passed 应拒绝"
else
  pass "W4 F1 suspect target_run_status=passed 被拒绝"
fi

# F2：真实存在的符号链接不能把报告路径带出 PROJECT_ROOT；未规范化 root 也拒绝。
mkdir -p "$TMP/w4_f2/root"
printf 'escape\n' > "$TMP/w4_f2/escape.c"
ln -s ../escape.c "$TMP/w4_f2/root/link"
if python3 - "$HERE/affinity_report.py" "$TMP/w4_f2/root" <<'PY'
import os, sys
sys.path.insert(0, os.path.dirname(sys.argv[1]))
import affinity_report
root = sys.argv[2]
ok = (not affinity_report.resolve_within(root, "link/escape.c")
      and not affinity_report.resolve_within(root + "/..", "etc/passwd"))
sys.exit(0 if ok else 1)
PY
then
  pass "W4 F2 resolve_within 符号链接与未规范化 root"
else
  fail "W4 F2 resolve_within 符号链接与未规范化 root"
fi

# F3：relpath 不接受 URL scheme。
if python3 - "$MOD/assets/affinity-report-schema.json" \
      "$FX/report-samples/invalid/w4_url_path.json" <<'PY'
import json, sys
from jsonschema import Draft202012Validator
schema = json.load(open(sys.argv[1], encoding="utf-8"))
report = json.load(open(sys.argv[2], encoding="utf-8"))
sys.exit(0 if list(Draft202012Validator(schema).iter_errors(report)) else 1)
PY
then
  pass "W4 F3 Schema 拒绝 URL relpath"
else
  fail "W4 F3 Schema 拒绝 URL relpath"
fi

# F4：脚本补齐 Schema 的时间、类型、非负计数与非空 reason 约束。
for f in w4_generated_at_empty.json w4_excluded_dirs_type.json w4_negative_count.json script_only_w4_reason_whitespace.json; do
  if python3 "$RPT" check "$FX/report-samples/invalid/$f" > "$TMP/w4_f4.log" 2>&1; then
    fail "W4 F4 应拒绝 $f"
  else
    pass "W4 F4 拒绝 $f"
  fi
done

# F5：含冒号/制表符的文件名被记录为不可读，输出仍是合法 JSON。
mkdir -p "$TMP/w4_f5/root" "$TMP/w4_f5/out"
printf 'int x;\n' > "$TMP/w4_f5/root/normal.c"
printf 'int x;\n' > "$TMP/w4_f5/root/bad:colon.c"
tab_file="$TMP/w4_f5/root/bad$(printf '\t')tab.c"
printf 'int x;\n' > "$tab_file"
if bash "$HERE/collect_candidates.sh" "$TMP/w4_f5/root" "$TMP/w4_f5/out" > "$TMP/w4_f5/coverage.json" \
   && python3 - "$TMP/w4_f5/coverage.json" <<'PY'
import json, sys
data = json.load(open(sys.argv[1], encoding="utf-8"))
cov = data["scan_coverage"]
ok = (cov["coverage_complete"] is False
      and cov["files_failed"] == 2
      and len(cov["unreadable_files"]) == 2
      and all(x["reason"] == "unsupported filename character" for x in cov["unreadable_files"]))
sys.exit(0 if ok else 1)
PY
then
  pass "W4 F5 特殊文件名记录与 coverage JSON"
else
  fail "W4 F5 特殊文件名记录与 coverage JSON"
fi

echo
if [ "$FAIL" -eq 0 ]; then echo "RESULT: ALL PASS"; else echo "RESULT: FAILED"; fi
exit "$FAIL"
