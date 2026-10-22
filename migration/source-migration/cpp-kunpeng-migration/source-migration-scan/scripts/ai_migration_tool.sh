#!/usr/bin/env bash
# 阶段 4：定位、下载并校验 Kunpeng AI Migration Tool（Linux-Kunpeng）。
# 查找到可用工具包或完成下载解压后，校验 `porting src-mig --help` 并将路径写入
# $WORK_DIR/reports/ai_migration_path.txt。

set -euo pipefail

# 直链下载基地址与候选版本列表（从新到旧），均可通过环境变量或命令行参数覆盖；
# DevKit 发布新版本后，在候选列表头部追加版本号即可
DEFAULT_BASE="https://kunpeng-repo.obs.cn-north-4.myhuaweicloud.com/Kunpeng%20DevKit"
PORTAL_URL="https://kunpeng-community.rnd.huawei.com/zh/developer/devkit/downloadNew"
CANDIDATE_VERSIONS=("26.2.RC1")

WORK_DIR=""
TOOL_DIR=""
ARCHIVE=""
VERSION="${AI_MIGRATION_TOOL_VERSION:-}"
DOWNLOAD_BASE="${AI_MIGRATION_TOOL_DOWNLOAD_BASE:-$DEFAULT_BASE}"
NO_DOWNLOAD=0

usage() {
  cat <<'EOF'
用法: ai_migration_tool.sh --work-dir <DIR> [选项]

选项:
  --work-dir <DIR>        迁移工作目录（必填）
  --tool-dir <DIR>        指定已有的工具包目录（包含 ai-migration 可执行文件）
  --archive <FILE>        指定手动下载的 DevKit-AI-Migration-Tool-*-Linux-Kunpeng.tar.gz
  --version <VER>         指定下载版本号（默认取 $AI_MIGRATION_TOOL_VERSION，未指定时按候选列表探测）
  --download-base <URL>   下载基地址（默认取 $AI_MIGRATION_TOOL_DOWNLOAD_BASE）
  --no-download           仅查找本地工具包，不尝试直链下载
  -h, --help              显示此帮助信息
EOF
}

# 解析命令行参数
while [[ $# -gt 0 ]]; do
  case "$1" in
    --work-dir)      WORK_DIR="${2:-}"; shift 2 ;;
    --tool-dir)      TOOL_DIR="${2:-}"; shift 2 ;;
    --archive)       ARCHIVE="${2:-}"; shift 2 ;;
    --version)       VERSION="${2:-}"; shift 2 ;;
    --download-base) DOWNLOAD_BASE="${2:-}"; shift 2 ;;
    --no-download)   NO_DOWNLOAD=1; shift ;;
    -h|--help)       usage; exit 0 ;;
    *) echo "错误: 未知参数 $1" >&2; usage >&2; exit 2 ;;
  esac
done

if [[ -z "$WORK_DIR" ]]; then
  echo "错误: 必须指定 --work-dir" >&2
  exit 2
fi

# 初始化工作目录下的报告、日志和下载子目录
mkdir -p "$WORK_DIR/reports" "$WORK_DIR/logs" "$WORK_DIR/downloads"
WORK_DIR=$(cd "$WORK_DIR" && pwd)
PATH_FILE="$WORK_DIR/reports/ai_migration_path.txt"
HELP_LOG="$WORK_DIR/logs/ai-migration-help.log"

# 校验候选二进制：检查文件存在、可执行权限以及 porting src-mig --help 返回 0
verify_and_save() {
  local bin="$1"
  local source_tag="$2"
  [[ -f "$bin" ]] || return 1
  chmod +x "$bin" 2>/dev/null || true
  "$bin" porting src-mig --help >"$HELP_LOG" 2>&1 || return 1
  local dir
  dir=$(cd "$(dirname "$bin")" && pwd)
  bin="$dir/ai-migration"
  printf 'AI_MIGRATION_DIR=%q\nAI_MIGRATION_BIN=%q\nexport AI_MIGRATION_DIR AI_MIGRATION_BIN\n' \
    "$dir" "$bin" > "$PATH_FILE"
  printf '{"execution_status":"ready","source":"%s","ai_migration_dir":"%s","binary":"%s","path_file":"%s"}\n' \
    "$source_tag" "$dir" "$bin" "$PATH_FILE"
}

# 失败退出时清理旧的路径记录文件并输出错误摘要
fail_exit() {
  local code="$1"
  local msg="$2"
  rm -f "$PATH_FILE"
  printf '{"execution_status":"failed","error_code":%d,"error":"%s","portal":"%s"}\n' \
    "$code" "$msg" "$PORTAL_URL"
  exit "$code"
}

# 在指定目录下查找最高版本的 DevKit-AI-Migration-Tool-*-Linux-Kunpeng/ai-migration
find_in_dir() {
  find "$1" -maxdepth 3 -type f \
    -path '*/DevKit-AI-Migration-Tool-*-Linux-Kunpeng/ai-migration' 2>/dev/null \
    | sort -Vr | head -n 1 || true
}

# 将压缩包解压到本次运行的独立目录，只校验本次解压出的工具包
extract_and_verify() {
  local archive="$1"
  local source_tag="$2"
  local extract_dir
  extract_dir=$(mktemp -d "$WORK_DIR/.ai-migration-extract.XXXXXX") || return 5
  if ! tar -xzf "$archive" -C "$extract_dir"; then
    rm -rf "$extract_dir"
    return 5
  fi
  local extracted_bin
  extracted_bin=$(find_in_dir "$extract_dir")
  if [[ -z "$extracted_bin" ]]; then
    rm -rf "$extract_dir"
    return 6
  fi

  local target_dir backup_dir
  target_dir="$WORK_DIR/$(basename "$(dirname "$extracted_bin")")"
  backup_dir="$extract_dir/.previous"
  if [[ -e "$target_dir" ]] && ! mv "$target_dir" "$backup_dir"; then
    rm -rf "$extract_dir"
    return 5
  fi
  if ! mv "$(dirname "$extracted_bin")" "$target_dir"; then
    [[ ! -e "$backup_dir" ]] || mv "$backup_dir" "$target_dir"
    rm -rf "$extract_dir"
    return 5
  fi
  if verify_and_save "$target_dir/ai-migration" "$source_tag"; then
    rm -rf "$extract_dir"
    return 0
  fi

  rm -rf "$target_dir"
  [[ ! -e "$backup_dir" ]] || mv "$backup_dir" "$target_dir"
  rm -rf "$extract_dir"
  return 6
}

# 探测远端是否存在指定 URL 的工具包（HEAD 请求，不下载内容）
url_exists() {
  if command -v curl >/dev/null 2>&1; then
    curl -fsSI --connect-timeout 15 --max-time 60 "$1" >/dev/null 2>&1
  else
    wget -q --spider --timeout=60 "$1" 2>/dev/null
  fi
}

# 1. 若用户通过 --tool-dir 显式指定了工具包目录，直接校验该目录（失败不再回退）
if [[ -n "$TOOL_DIR" ]]; then
  if verify_and_save "$TOOL_DIR/ai-migration" "user"; then
    exit 0
  fi
  fail_exit 6 "指定的工具包目录无效或校验失败: $TOOL_DIR"
fi

# 2. 未指定 --archive 时，优先复用环境变量 AI_MIGRATION_DIR 和工作目录中已有的工具包
if [[ -z "$ARCHIVE" ]]; then
  if [[ -n "${AI_MIGRATION_DIR:-}" ]] && verify_and_save "$AI_MIGRATION_DIR/ai-migration" "env"; then
    exit 0
  fi
  EXISTING_BIN=$(find_in_dir "$WORK_DIR")
  if [[ -n "$EXISTING_BIN" ]] && verify_and_save "$EXISTING_BIN" "work_dir"; then
    exit 0
  fi
fi

# 3. 若用户通过 --archive 指定了手动下载的压缩包，解压到工作目录并校验
if [[ -n "$ARCHIVE" ]]; then
  [[ -f "$ARCHIVE" ]] || fail_exit 5 "找不到指定的压缩包: $ARCHIVE"
  if extract_and_verify "$ARCHIVE" "archive"; then
    exit 0
  else
    code=$?
    case "$code" in
      5) fail_exit 5 "工具包解压失败: $ARCHIVE" ;;
      *) fail_exit 6 "解压后的工具包校验失败: $ARCHIVE" ;;
    esac
  fi
fi

# 4. 仅查找本地模式下未命中则直接返回
if (( NO_DOWNLOAD == 1 )); then
  fail_exit 3 "本地未找到可用的 AI Migration Tool"
fi

# 5. 解析下载版本并直链下载：显式指定版本时仅探测该版本，否则按候选列表从新到旧探测
command -v curl >/dev/null 2>&1 || command -v wget >/dev/null 2>&1 \
  || fail_exit 4 "系统未安装 curl 或 wget，无法自动下载工具包"
if [[ -n "$VERSION" ]]; then
  VERSIONS=("$VERSION")
else
  VERSIONS=("${CANDIDATE_VERSIONS[@]}")
fi
DOWNLOAD_URL=""
for ver in "${VERSIONS[@]}"; do
  ARCHIVE_NAME="DevKit-AI-Migration-Tool-${ver}-Linux-Kunpeng.tar.gz"
  DOWNLOAD_URL="${DOWNLOAD_BASE%/}/Kunpeng%20DevKit%20${ver}/${ARCHIVE_NAME}"
  if url_exists "$DOWNLOAD_URL"; then
    break
  fi
  DOWNLOAD_URL=""
done
[[ -n "$DOWNLOAD_URL" ]] || fail_exit 4 "未探测到可下载的工具包版本: ${VERSIONS[*]}"
DEST_ARCHIVE="$WORK_DIR/downloads/$ARCHIVE_NAME"

if command -v curl >/dev/null 2>&1; then
  curl -fL --retry 2 --connect-timeout 30 "$DOWNLOAD_URL" -o "$DEST_ARCHIVE" \
    || fail_exit 4 "默认直链下载失败: $DOWNLOAD_URL"
else
  wget -q --tries=3 --timeout=30 -O "$DEST_ARCHIVE" "$DOWNLOAD_URL" \
    || fail_exit 4 "默认直链下载失败: $DOWNLOAD_URL"
fi

# 6. 解压下载好的工具包并执行校验
if extract_and_verify "$DEST_ARCHIVE" "download"; then
  exit 0
else
  code=$?
  case "$code" in
    5) fail_exit 5 "下载的工具包解压失败: $DEST_ARCHIVE" ;;
    *) fail_exit 6 "下载的工具包校验失败（请确认当前环境为 Linux aarch64）" ;;
  esac
fi
