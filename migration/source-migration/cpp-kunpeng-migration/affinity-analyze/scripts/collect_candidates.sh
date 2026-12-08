#!/usr/bin/env bash
# ==============================================================================
# Affinity Analyze 候选线索抽取与覆盖度审计脚本（阶段 4.1.5，步骤 3.1）
#
# 一、模块定位与设计原则
#   本脚本承担鲲鹏亲和分析的前置机械采集职责：在严格只读的前提下遍历待迁移
#   C/C++ 源码目录（PROJECT_ROOT），面向以下三类平台亲和风险抽取文本候选线索，
#   并生成可审计的覆盖度统计清单：
#     1. PORT-PAGESIZE-001 （R1）：操作系统页大小硬编码假设；
#     2. PORT-CACHELINE-004（R2）：处理器缓存行（CacheLine）大小硬编码；
#     3. PORT-PACKED-005   （R3）：packed 紧凑结构体布局与原子操作混用。
#   设计上遵循三项刚性约束：
#     (a) 确定性与只读隔离：绝不修改 PROJECT_ROOT 内任何文件，仅将产物写入 OUT_DIR；
#     (b) 线索与结论分离：本脚本仅执行词法/正则层面的候选召回，不作语义定性，
#         最终结论须由主控代理结合 references/ 下三条判定细则逐条核查源码上下文；
#     (c) 最小运行依赖：仅依赖 POSIX/GNU 基础文本工具（bash/find/grep/awk/sed/sort），
#         无需 Python 解释器或第三方依赖，确保在受限迁移环境下稳定执行。
#
# 二、调用接口与退出码约定
#   用法：
#     collect_candidates.sh <PROJECT_ROOT> <OUT_DIR> [排除目录(相对 PROJECT_ROOT)...]
#   退出码：
#     0  执行成功并输出完整覆盖度统计；
#     2  参数数量不足或 PROJECT_ROOT 目录无效；
#     3  OUT_DIR 创建失败或不可写。
#
# 三、输出产物清单（均落盘于 OUT_DIR）
#   - scan_files.txt            本次发现的全部目标源码文件清单（相对路径，已排序）
#   - scan_readable.txt         经权限与 I/O 探活后实际参与检索的可读文件清单
#   - unreadable_files.tsv      不可读文件明细（<相对路径>\t<不可读原因>）
#   - scan_errors.log           find/grep 标准错误输出日志（严禁静默丢弃错误）
#   - candidates_r1.txt         R1 候选行（<P1|P2>\t<文件:行号:源码行>）
#   - r1_p3_skipped.txt         R1 批量跳过的裸数字候选（P3，仅保留用于过程审计）
#   - candidates_r2.txt         R2 候选行（<文件:行号:源码行>）
#   - candidates_r3_packed.txt  R3 packed 布局声明候选
#   - candidates_r3_atomic.txt  R3 原子操作与并发原语候选
#   - scan_coverage.json        覆盖度统计摘要（同时向 stdout 输出单行 JSON）
# ==============================================================================

set -u

# 统一失败退出函数：输出机器可读的单行失败 JSON 并返回约定退出码。
fail() { printf '{"execution_status":"failed","error":"%s"}\n' "$1"; exit "$2"; }

# ---------------- 阶段一：参数合法性校验与目录排除策略构建 ----------------
[ $# -ge 2 ] || fail "usage: collect_candidates.sh <PROJECT_ROOT> <OUT_DIR> [exclude_dir...]" 2
ROOT=$1
OUT=$2
shift 2
[ -d "$ROOT" ] || fail "PROJECT_ROOT not found: $ROOT" 2
mkdir -p "$OUT" || fail "OUT_DIR not writable: $OUT" 3
[ -w "$OUT" ] || fail "OUT_DIR not writable: $OUT" 3
OUT=$(cd "$OUT" && pwd)

# 默认排除版本控制目录及主流构建系统的中间产物目录，避免扫描外部派生代码。
DEFAULT_EXCL=".git build out bazel-bin bazel-out bazel-testlogs cmake-build-debug cmake-build-release node_modules"

PRUNE=()
for d in $DEFAULT_EXCL; do
  PRUNE+=( -name "$d" -o )
done

# 规范化调用方传入的相对排除路径，与 DevKit 扫描排除范围保持同构。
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

# ---------------- 阶段二：基于 NUL 分隔的源码遍历与可读性审计 ----------------
# 说明：
#   1. 全程采用 -print0 与 NUL 记录，防止含换行符或特殊空白的文件名被误拆为多行；
#   2. 文件名中若含冒号或控制字符，将破坏 "文件:行号:源码行" 的定界协议，故提前归类为不可读；
#   3. 先逐一探测可读性，再仅对可读集合执行 grep，避免同一不可读文件既计入 files_failed
#      又在 stderr 中重复计入 grep_errors，确保覆盖统计两类计数相互正交。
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
  # 使用 test -r 与单字节试读联合验证真实可读性（兼顾普通权限与挂载 I/O 异常）。
  if [ -r "$f" ] && head -c 1 -- "$f" >/dev/null 2>> "$ERR_LOG"; then
    printf '%s\n' "$f" >> "$OUT/scan_readable.txt"
  else
    printf '%s\tunreadable (permission or IO error)\n' "$f" >> "$OUT/unreadable_files.tsv"
    printf '%s\0%s\0' "$f" 'unreadable (permission or IO error)' >> "$OUT/.unreadable_files.nul"
    UNREADABLE_COUNT=$((UNREADABLE_COUNT + 1))
  fi
done < "$OUT/scan_files.txt"

# 封装批量 grep 辅助函数：通过 NUL 管道喂给 xargs，保障超长文件列表下的吞吐与空格安全性。
run_grep() {  # $1 = 扩展正则；输出 <文件:行号:源码行>
  if [ -s "$OUT/scan_readable.txt" ]; then
    tr '\n' '\0' < "$OUT/scan_readable.txt" | xargs -0 grep -nHE -e "$1" -- 2>> "$ERR_LOG" || true
  fi
  return 0
}
run_grep_l() {  # $1 = 扩展正则；仅输出命中文件相对路径
  if [ -s "$OUT/scan_readable.txt" ]; then
    tr '\n' '\0' < "$OUT/scan_readable.txt" | xargs -0 grep -lE -e "$1" -- 2>> "$ERR_LOG" || true
  fi
  return 0
}
count() { if [ -f "$1" ]; then wc -l < "$1" | tr -d ' '; else echo 0; fi; }

# ---------------- 阶段三：三类亲和风险的分层候选抽取 ----------------

# 3.1 R1（PORT-PAGESIZE-001）：页大小硬编码线索采集与 P1/P2/P3 三级分层
#   - R1_CONST：涵盖 4096/0x1000/4095/0xfff、1<<12/>>12 移位、PAGE_* 宏及运行时查询接口；
#   - R1_API  ：与操作系统虚拟内存页对齐语义直接相关的系统调用集合；
#   - R1_PAGEISH / R1_DEF：无直接接口共现时，用于识别跨文件页语义常量定义及掩码推导。
R1_CONST='(^|[^0-9A-Za-z_])(4096|0[xX]1000|4095|0[xX][fF][fF][fF])[uUlL]*([^0-9A-Za-z_]|$)|1[uUlL]*[[:space:]]*<<[[:space:]]*12([^0-9]|$)|>>[[:space:]]*12([^0-9]|$)|PAGE_?(SIZE|SHIFT|MASK)|_SC_PAGE_?SIZE|getpagesize'
R1_API='(^|[^A-Za-z0-9_])(mmap|mmap64|mprotect|munmap|mremap|madvise|msync|mlock|munlock|posix_memalign|memalign|valloc|pvalloc|shmat|sbrk)[[:space:]]*\('
R1_PAGEISH='[Pp][Aa][Gg][Ee]|~[[:space:]]*\(|0[xX][fF][fF][fF]|4095|<<[[:space:]]*12|>>[[:space:]]*12'
R1_DEF='#[[:space:]]*define[[:space:]]+[A-Za-z_][A-Za-z0-9_]*[[:space:]]+\(?[[:space:]]*(4096|0[xX]1000)|=[[:space:]]*(4096|0[xX]1000)[uUlL]*[[:space:]]*[;,}]'

run_grep "$R1_CONST" > "$OUT/.r1_raw"
run_grep_l "$R1_API" > "$OUT/.r1_api_files"

# P1 优先级：所在文件同时存在内存映射或保护类系统调用，必须逐条追踪参数传递路径。
awk -F: -v apifile="$OUT/.r1_api_files" '
  BEGIN { while ((getline l < apifile) > 0) api[l] = 1 }
  { if ($1 in api) print "P1\t" $0; else print $0 > rest }
' rest="$OUT/.r1_rest" "$OUT/.r1_raw" > "$OUT/candidates_r1.txt"
[ -f "$OUT/.r1_rest" ] || : > "$OUT/.r1_rest"

# P2 优先级：文件内无直接内存接口，但命中页语义命名、掩码/移位或常量定义，须跨文件追踪引用。
grep -E -e "$R1_PAGEISH" -e "$R1_DEF" "$OUT/.r1_rest" | sed 's/^/P2\t/' >> "$OUT/candidates_r1.txt"
# P3 降噪归档：普通缓冲区长度等裸数字（如 char buf[4096]），不进入判定但保留审计明细。
grep -vE -e "$R1_PAGEISH" -e "$R1_DEF" "$OUT/.r1_rest" > "$OUT/r1_p3_skipped.txt"

# 3.2 R2（PORT-CACHELINE-004）：缓存行布局与查询线索采集
#   同时召回编译期对齐修饰符与运行期/标准库查询接口（便于区分 confirmed 与 excluded 基准实践）。
R2_RE='[Cc][Aa][Cc][Hh][Ee]_?[Ll][Ii][Nn][Ee]|(^|[^A-Za-z0-9_])_?[Aa]lignas[[:space:]]*\(|__attribute__[[:space:]]*\(\([[:space:]]*_*aligned|__declspec[[:space:]]*\([[:space:]]*align|hardware_(destructive|constructive)_interference_size|_SC_LEVEL[0-9]_[DI]CACHE_LINESIZE|coherency_line_size'
run_grep "$R2_RE" > "$OUT/candidates_r2.txt"

# 3.3 R3（PORT-PACKED-005）：packed 布局声明与原子操作双通道采集
#   分为结构体布局声明与原子原语调用两个独立清单，供步骤 3.2 按头文件包含与调用链配对核查。
R3_PACK='__attribute__[[:space:]]*\(\([^)]*packed|#[[:space:]]*pragma[[:space:]]+pack|(^|[^A-Za-z0-9_])__packed([^A-Za-z0-9_]|$)|__pragma[[:space:]]*\([[:space:]]*pack'
# 原子操作采用宽口径匹配：除标准与内建原子接口外，将含 atomic/cas/cmpxchg 的自定义封装一并纳入线索。
R3_ATOM='[Aa][Tt][Oo][Mm][Ii][Cc]|__sync_[a-z0-9_]+|compare_exchange|compare_and_swap|[Cc]mpxchg|(^|[^A-Za-z])[Cc][Aa][Ss]([^A-Za-z]|$)|\.fetch_(add|sub|and|or|xor)[[:space:]]*\('
run_grep "$R3_PACK" > "$OUT/candidates_r3_packed.txt"
run_grep "$R3_ATOM" > "$OUT/candidates_r3_atomic.txt"

rm -f "$OUT/.r1_raw" "$OUT/.r1_rest" "$OUT/.r1_api_files"

# ---------------- 阶段四：确定性 JSON 转义与覆盖度统计输出 ----------------
# 按字节遍历文本并转义全部控制字符与反斜杠/引号，确保任意路径或错误描述均能拼出合法 JSON。
json_escape() {
  local text=$1 out="" ch code i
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
# 仅统计 find/grep 产生的真实标准错误行数；不可读文件已前置剥离并计入 FILES_FAILED。
GREP_ERRORS=$(count "$ERR_LOG")

UNREADABLE_JSON=""
while IFS= read -r -d '' ufile && IFS= read -r -d '' ureason; do
  [ -n "$UNREADABLE_JSON" ] && UNREADABLE_JSON="$UNREADABLE_JSON,"
  UNREADABLE_JSON="$UNREADABLE_JSON{\"file\":\"$(json_escape "$ufile")\",\"reason\":\"$(json_escape "$ureason")\"}"
done < "$OUT/.unreadable_files.nul"
rm -f "$OUT/.unreadable_files.nul"

# 覆盖完整性不变量：仅当不可读文件数与检索报错数同时为零时，方可判定为完整覆盖。
if [ "$FILES_FAILED" -eq 0 ] && [ "$GREP_ERRORS" -eq 0 ]; then
  COMPLETE=true
else
  COMPLETE=false
fi

R1_P1=$(grep -c '^P1' "$OUT/candidates_r1.txt" 2>/dev/null); R1_P1=${R1_P1:-0}
R1_P2=$(grep -c '^P2' "$OUT/candidates_r1.txt" 2>/dev/null); R1_P2=${R1_P2:-0}

# 结构边界约定：顶层 execution_status 表征本收集脚本自身状态，
# scan_coverage 对象则与 Schema 1.2 完全同构，供报告生成阶段原样抄录。
SUMMARY=$(printf '{"execution_status":"completed","scan_coverage":{"files_found":%s,"files_read":%s,"files_failed":%s,"unreadable_files":[%s],"grep_errors":%s,"coverage_complete":%s,"excluded_dirs":[%s],"r1_p1":%s,"r1_p2":%s,"r1_p3_skipped":%s,"r2":%s,"r3_packed":%s,"r3_atomic":%s}}' \
  "$FILES_FOUND" "$FILES_READ" "$FILES_FAILED" "$UNREADABLE_JSON" "$GREP_ERRORS" "$COMPLETE" "$EXCL_JSON" \
  "$R1_P1" "$R1_P2" \
  "$(count "$OUT/r1_p3_skipped.txt")" "$(count "$OUT/candidates_r2.txt")" \
  "$(count "$OUT/candidates_r3_packed.txt")" "$(count "$OUT/candidates_r3_atomic.txt")")
printf '%s\n' "$SUMMARY" > "$OUT/scan_coverage.json"
printf '%s\n' "$SUMMARY"
exit 0
