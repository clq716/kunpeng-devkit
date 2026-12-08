#!/usr/bin/env bash
# Affinity Analyze 候选收集（确定性；只读 PROJECT_ROOT；仅依赖 bash / find / grep / awk / sed / sort）
#
# 用法：
#   collect_candidates.sh <PROJECT_ROOT> <OUT_DIR> [排除目录(相对 PROJECT_ROOT)...]
#
# 输出（均写入 OUT_DIR）：
#   scan_files.txt              本次发现的源文件清单（相对 PROJECT_ROOT）
#   scan_readable.txt           其中成功读取、实际参与 grep 的文件（相对 PROJECT_ROOT）
#   unreadable_files.tsv        未能读取的文件与原因，每行 <文件>TAB<原因>
#   scan_errors.log             find / grep 输出到 stderr 的错误行（不得再静默丢弃）
#   candidates_r1.txt           R1 候选：<P1|P2><TAB>文件:行号:源码行
#   r1_p3_skipped.txt           R1 的 P3（裸数字，批量跳过）明细，仅供审计
#   candidates_r2.txt           R2 候选：文件:行号:源码行
#   candidates_r3_packed.txt    R3 的 packed 布局声明候选
#   candidates_r3_atomic.txt    R3 的原子操作候选
#   scan_coverage.json          覆盖统计（同时打印到 stdout，单行 JSON）
#
# 覆盖统计字段（与 assets/affinity-report-schema.json 的 scan_coverage 对应）：
#   files_found / files_read / files_failed / unreadable_files[] / grep_errors / coverage_complete
#   coverage_complete 仅当 files_failed=0 且 grep_errors=0 时为 true。
#   "完成"不等于"全覆盖"：调用方必须原样抄录本文件的统计，不得把不完整标成完整。
#
# 退出码：0 成功；2 参数或 PROJECT_ROOT 无效；3 OUT_DIR 不可写
#
# 本脚本只找"候选"，不下结论；结论由 affinity-analyze.md 的 3.2 节按 references 判定。

set -u

fail() { printf '{"execution_status":"failed","error":"%s"}\n' "$1"; exit "$2"; }

[ $# -ge 2 ] || fail "usage: collect_candidates.sh <PROJECT_ROOT> <OUT_DIR> [exclude_dir...]" 2
ROOT=$1
OUT=$2
shift 2
[ -d "$ROOT" ] || fail "PROJECT_ROOT not found: $ROOT" 2
mkdir -p "$OUT" || fail "OUT_DIR not writable: $OUT" 3
[ -w "$OUT" ] || fail "OUT_DIR not writable: $OUT" 3
OUT=$(cd "$OUT" && pwd)

# 默认排除：版本库与常见构建产物目录（按目录名）
DEFAULT_EXCL=".git build out bazel-bin bazel-out bazel-testlogs cmake-build-debug cmake-build-release node_modules"

PRUNE=()
for d in $DEFAULT_EXCL; do
  PRUNE+=( -name "$d" -o )
done
USER_EXCL=()
for p in "$@"; do
  p=${p%/}
  p=${p#./}
  [ -n "$p" ] || continue
  USER_EXCL+=( "$p" )
  PRUNE+=( -path "./$p" -o )
done

cd "$ROOT" || fail "cannot enter PROJECT_ROOT: $ROOT" 2

ERR_LOG="$OUT/scan_errors.log"
: > "$ERR_LOG"

# ---------------- 文件发现与读取检查 ----------------
# find 的错误不再丢进 /dev/null：写入 scan_errors.log 并计入 grep_errors（扫描错误数）。
# 使用 NUL 分隔，避免换行、制表符等文件名被静默拆成多条记录。
: > "$OUT/scan_files.txt"
: > "$OUT/scan_readable.txt"
: > "$OUT/unreadable_files.tsv"
: > "$OUT/.unreadable_files.nul"
DISCOVERED_COUNT=0
UNREADABLE_COUNT=0
while IFS= read -r -d '' f; do
  f=${f#./}
  case "$f" in
    *.c|*.cc|*.cpp|*.cxx|*.h|*.hh|*.hpp|*.hxx|*.inl|*.inc) ;;
    *) continue ;;
  esac
  DISCOVERED_COUNT=$((DISCOVERED_COUNT + 1))
  case "$f" in
    *:*|*[[:cntrl:]]*)
      printf '%s\tunsupported filename character\n' "$f" >> "$OUT/unreadable_files.tsv"
      printf '%s\0%s\0' "$f" 'unsupported filename character' >> "$OUT/.unreadable_files.nul"
      UNREADABLE_COUNT=$((UNREADABLE_COUNT + 1))
      ;;
    *) printf '%s\n' "$f" >> "$OUT/scan_files.txt" ;;
  esac
done < <(find . \( -type d \( "${PRUNE[@]}" -false \) -prune \) -o -type f -print0 2>> "$ERR_LOG")
LC_ALL=C sort -o "$OUT/scan_files.txt" "$OUT/scan_files.txt"

while IFS= read -r f; do
  if [ -r "$f" ] && head -c 1 -- "$f" >/dev/null 2>> "$ERR_LOG"; then
    printf '%s\n' "$f" >> "$OUT/scan_readable.txt"
  else
    printf '%s\tunreadable (permission or IO error)\n' "$f" >> "$OUT/unreadable_files.tsv"
    printf '%s\0%s\0' "$f" 'unreadable (permission or IO error)' >> "$OUT/.unreadable_files.nul"
    UNREADABLE_COUNT=$((UNREADABLE_COUNT + 1))
  fi
done < "$OUT/scan_files.txt"

# 只对成功读取的文件执行 grep，避免同一文件既计入 files_failed 又计入 grep_errors
run_grep() {  # $1 = 扩展正则；输出 文件:行号:源码行
  if [ -s "$OUT/scan_readable.txt" ]; then
    tr '\n' '\0' < "$OUT/scan_readable.txt" | xargs -0 grep -nHE -e "$1" -- 2>> "$ERR_LOG" || true
  fi
  return 0
}
run_grep_l() {  # $1 = 扩展正则；输出命中的文件名
  if [ -s "$OUT/scan_readable.txt" ]; then
    tr '\n' '\0' < "$OUT/scan_readable.txt" | xargs -0 grep -lE -e "$1" -- 2>> "$ERR_LOG" || true
  fi
  return 0
}
count() { if [ -f "$1" ]; then wc -l < "$1" | tr -d ' '; else echo 0; fi; }

# ---------------- R1：页大小硬编码 ----------------
R1_CONST='(^|[^0-9A-Za-z_])(4096|0[xX]1000|4095|0[xX][fF][fF][fF])[uUlL]*([^0-9A-Za-z_]|$)|1[uUlL]*[[:space:]]*<<[[:space:]]*12([^0-9]|$)|>>[[:space:]]*12([^0-9]|$)|PAGE_?(SIZE|SHIFT|MASK)|_SC_PAGE_?SIZE|getpagesize'
R1_API='(^|[^A-Za-z0-9_])(mmap|mmap64|mprotect|munmap|mremap|madvise|msync|mlock|munlock|posix_memalign|memalign|valloc|pvalloc|shmat|sbrk)[[:space:]]*\('
R1_PAGEISH='[Pp][Aa][Gg][Ee]|~[[:space:]]*\(|0[xX][fF][fF][fF]|4095|<<[[:space:]]*12|>>[[:space:]]*12'
R1_DEF='#[[:space:]]*define[[:space:]]+[A-Za-z_][A-Za-z0-9_]*[[:space:]]+\(?[[:space:]]*(4096|0[xX]1000)|=[[:space:]]*(4096|0[xX]1000)[uUlL]*[[:space:]]*[;,}]'

run_grep "$R1_CONST" > "$OUT/.r1_raw"
run_grep_l "$R1_API" > "$OUT/.r1_api_files"

# P1：所在文件含内存映射/分配接口（S1 触发线索的放宽形式：同文件）
awk -F: -v apifile="$OUT/.r1_api_files" '
  BEGIN { while ((getline l < apifile) > 0) api[l] = 1 }
  { if ($1 in api) print "P1\t" $0; else print $0 > rest }
' rest="$OUT/.r1_rest" "$OUT/.r1_raw" > "$OUT/candidates_r1.txt"
[ -f "$OUT/.r1_rest" ] || : > "$OUT/.r1_rest"

# P2：文件内无内存接口，但该行带页语义命名、掩码/移位形态，或是常量定义（需追踪引用）
grep -E -e "$R1_PAGEISH" -e "$R1_DEF" "$OUT/.r1_rest" | sed 's/^/P2\t/' >> "$OUT/candidates_r1.txt"
# P3：其余裸数字（如 char buf[4096]、read(fd, buf, 4096)），批量跳过，只计数
grep -vE -e "$R1_PAGEISH" -e "$R1_DEF" "$OUT/.r1_rest" > "$OUT/r1_p3_skipped.txt"

# ---------------- R2：CacheLine 硬编码 ----------------
R2_RE='[Cc][Aa][Cc][Hh][Ee]_?[Ll][Ii][Nn][Ee]|(^|[^A-Za-z0-9_])_?[Aa]lignas[[:space:]]*\(|__attribute__[[:space:]]*\(\([[:space:]]*_*aligned|__declspec[[:space:]]*\([[:space:]]*align|hardware_(destructive|constructive)_interference_size|_SC_LEVEL[0-9]_[DI]CACHE_LINESIZE|coherency_line_size'
run_grep "$R2_RE" > "$OUT/candidates_r2.txt"

# ---------------- R3：packed 与原子操作 ----------------
R3_PACK='__attribute__[[:space:]]*\(\([^)]*packed|#[[:space:]]*pragma[[:space:]]+pack|(^|[^A-Za-z0-9_])__packed([^A-Za-z0-9_]|$)|__pragma[[:space:]]*\([[:space:]]*pack'
# 宽匹配：函数名里带 atomic / cas / cmpxchg 的封装（含项目外实现的封装）也要进入候选
R3_ATOM='[Aa][Tt][Oo][Mm][Ii][Cc]|__sync_[a-z0-9_]+|compare_exchange|compare_and_swap|[Cc]mpxchg|(^|[^A-Za-z])[Cc][Aa][Ss]([^A-Za-z]|$)|\.fetch_(add|sub|and|or|xor)[[:space:]]*\('
run_grep "$R3_PACK" > "$OUT/candidates_r3_packed.txt"
run_grep "$R3_ATOM" > "$OUT/candidates_r3_atomic.txt"

rm -f "$OUT/.r1_raw" "$OUT/.r1_rest" "$OUT/.r1_api_files"

# ---------------- 覆盖统计 ----------------
json_escape() {
  local text=$1 out="" ch code i
  # Iterate over bytes so every control character is escaped as valid JSON.
  local LC_ALL=C
  for ((i = 0; i < ${#text}; i++)); do
    ch=${text:i:1}
    case "$ch" in
      '\\') out+='\\\\' ;;
      '"') out+='\\"' ;;
      $'\b') out+='\\b' ;;
      $'\f') out+='\\f' ;;
      $'\n') out+='\\n' ;;
      $'\r') out+='\\r' ;;
      $'\t') out+='\\t' ;;
      *)
        if [[ "$ch" == *[[:cntrl:]]* ]]; then
          printf -v code '%04x' "'$ch"
          out+="\\u$code"
        else
          out+="$ch"
        fi
        ;;
    esac
  done
  printf '%s' "$out"
}
EXCL_JSON=""
for d in $DEFAULT_EXCL ${USER_EXCL[@]+"${USER_EXCL[@]}"}; do
  [ -n "$EXCL_JSON" ] && EXCL_JSON="$EXCL_JSON,"
  EXCL_JSON="$EXCL_JSON\"$(json_escape "$d")\""
done

FILES_FOUND=$DISCOVERED_COUNT
FILES_READ=$(count "$OUT/scan_readable.txt")
FILES_FAILED=$UNREADABLE_COUNT
# 扫描错误：find / grep 的 stderr 行数（不含因不可读而被排除的文件，那些已计入 files_failed）
GREP_ERRORS=$(count "$ERR_LOG")
UNREADABLE_JSON=""
while IFS= read -r -d '' ufile && IFS= read -r -d '' ureason; do
  [ -n "$UNREADABLE_JSON" ] && UNREADABLE_JSON="$UNREADABLE_JSON,"
  UNREADABLE_JSON="$UNREADABLE_JSON{\"file\":\"$(json_escape "$ufile")\",\"reason\":\"$(json_escape "$ureason")\"}"
done < "$OUT/.unreadable_files.nul"
rm -f "$OUT/.unreadable_files.nul"

if [ "$FILES_FAILED" -eq 0 ] && [ "$GREP_ERRORS" -eq 0 ]; then
  COMPLETE=true
else
  COMPLETE=false
fi

R1_P1=$(grep -c '^P1' "$OUT/candidates_r1.txt" 2>/dev/null); R1_P1=${R1_P1:-0}
R1_P2=$(grep -c '^P2' "$OUT/candidates_r1.txt" 2>/dev/null); R1_P2=${R1_P2:-0}

# 输出结构：顶层 execution_status 是脚本自身状态；scan_coverage 对象可直接抄进报告
SUMMARY=$(printf '{"execution_status":"completed","scan_coverage":{"files_found":%s,"files_read":%s,"files_failed":%s,"unreadable_files":[%s],"grep_errors":%s,"coverage_complete":%s,"excluded_dirs":[%s],"r1_p1":%s,"r1_p2":%s,"r1_p3_skipped":%s,"r2":%s,"r3_packed":%s,"r3_atomic":%s}}' \
  "$FILES_FOUND" "$FILES_READ" "$FILES_FAILED" "$UNREADABLE_JSON" "$GREP_ERRORS" "$COMPLETE" "$EXCL_JSON" \
  "$R1_P1" "$R1_P2" \
  "$(count "$OUT/r1_p3_skipped.txt")" "$(count "$OUT/candidates_r2.txt")" \
  "$(count "$OUT/candidates_r3_packed.txt")" "$(count "$OUT/candidates_r3_atomic.txt")")
printf '%s\n' "$SUMMARY" > "$OUT/scan_coverage.json"
printf '%s\n' "$SUMMARY"
exit 0
