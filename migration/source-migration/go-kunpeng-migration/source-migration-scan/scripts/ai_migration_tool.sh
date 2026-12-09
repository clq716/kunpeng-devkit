#!/usr/bin/env bash
# 阶段 4：定位、下载并校验 Kunpeng AI Migration Tool（Linux-Kunpeng）。
# 查找到可用工具包或完成下载解压后，校验 `porting src-mig --help` 并将路径写入
# $WORK_DIR/reports/ai_migration_path.txt。

set -euo pipefail

SCRIPT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
TOOLS_JSON="${AI_MIGRATION_TOOLS_JSON:-$(cd "$SCRIPT_DIR/.." && pwd)/assets/migration-tools.json}"
OPT_TOOLS_DIR="${AI_MIGRATION_OPT_DIR:-/opt/kunpeng-migration/tools}"
MANIFEST="${AI_MIGRATION_MANIFEST:-/opt/kunpeng-migration/manifest.json}"
PORTAL_URL="https://kunpeng-community.rnd.huawei.com/zh/developer/devkit/downloadNew"

WORK_DIR=""
TOOL_DIR=""
ARCHIVE=""
NO_DOWNLOAD=0

usage() {
  cat <<'EOF'
用法: ai_migration_tool.sh --work-dir <DIR> [选项]

选项:
  --work-dir <DIR>    迁移工作目录（必填）
  --tool-dir <DIR>    指定用户提供的工具包目录（将保存到 /opt/kunpeng-migration/tools 下）
  --archive <FILE>    指定用户提供的工具包压缩包（将解压保存到 /opt/kunpeng-migration/tools 下）
  --no-download       仅查找本地工具包，不尝试直链下载
  -h, --help          显示此帮助信息
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --work-dir)    WORK_DIR="${2:-}"; shift 2 ;;
    --tool-dir)    TOOL_DIR="${2:-}"; shift 2 ;;
    --archive)     ARCHIVE="${2:-}"; shift 2 ;;
    --no-download) NO_DOWNLOAD=1; shift ;;
    -h|--help)     usage; exit 0 ;;
    *) echo "错误: 未知参数 $1" >&2; usage >&2; exit 2 ;;
  esac
done

[[ -n "$WORK_DIR" ]] || { echo "错误: 必须指定 --work-dir" >&2; exit 2; }
mkdir -p "$WORK_DIR/reports" "$WORK_DIR/logs" "$WORK_DIR/downloads"
WORK_DIR=$(cd "$WORK_DIR" && pwd)
PATH_FILE="$WORK_DIR/reports/ai_migration_path.txt"
HELP_LOG="$WORK_DIR/logs/ai-migration-help.log"

verify_and_save() {
  local bin="$1" source_tag="$2" dir
  [[ -f "$bin" ]] || return 1
  chmod +x "$bin" 2>/dev/null || true
  "$bin" porting src-mig --help >"$HELP_LOG" 2>&1 || return 1
  dir=$(cd "$(dirname "$bin")" && pwd)
  bin="$dir/ai-migration"
  printf 'AI_MIGRATION_DIR=%q\nAI_MIGRATION_BIN=%q\nexport AI_MIGRATION_DIR AI_MIGRATION_BIN\n' \
    "$dir" "$bin" > "$PATH_FILE"
  printf '{"execution_status":"ready","source":"%s","ai_migration_dir":"%s","binary":"%s","path_file":"%s"}\n' \
    "$source_tag" "$dir" "$bin" "$PATH_FILE"
}

fail_exit() {
  rm -f "$PATH_FILE"
  # OSC 8 终端超链接：支持的终端可点击跳转，不支持的终端降级显示纯文本 URL
  printf '手动下载页面: \033]8;;%s\033\\%s\033]8;;\033\\n' "$PORTAL_URL" "$PORTAL_URL" >&2
  printf '{"execution_status":"failed","error_code":%d,"error":"%s","portal":"%s"}\n' \
    "$1" "$2" "$PORTAL_URL"
  exit "$1"
}

# 阶段 1 的 tool_installer.py 装好后会登记 ai_migration；登记表优先于目录扫描。
registry_bin() {
  [[ -f "$MANIFEST" ]] || return 0
  local value
  value=$(grep -oE '"ai_migration"[[:space:]]*:[[:space:]]*"[^"]+"' "$MANIFEST" 2>/dev/null \
    | head -n 1 | cut -d'"' -f4 || true)
  [[ -n "$value" ]] || return 0
  if [[ -d "$value" ]]; then value="$value/ai-migration"; fi
  if [[ -f "$value" ]]; then printf '%s\n' "$value"; fi
  return 0
}

find_in_dir() {
  [[ -d "$1" ]] || return 0
  find "$1" -maxdepth 3 -type f -name 'ai-migration' 2>/dev/null | sort -Vr | head -n 1 || true
}

# 将已准备好的工具包目录原子落盘到 dest_root 下并校验，失败则恢复旧目录
place_and_verify() {
  local stage_root="$1" pkg_dir="$2" dest_root="$3" source_tag="$4"
  local pkg_name target_dir backup_dir="$stage_root/.previous"
  pkg_name=$(basename "$pkg_dir")
  [[ "$pkg_dir" != "$stage_root" ]] || pkg_name="DevKit-AI-Migration-Tool-Linux-Kunpeng"
  target_dir="$dest_root/$pkg_name"
  if [[ -e "$target_dir" ]] && ! mv "$target_dir" "$backup_dir"; then
    rm -rf "$stage_root"; return 5
  fi
  if [[ "$pkg_dir" == "$stage_root" ]]; then
    mkdir -p "$target_dir" && mv "$stage_root"/* "$target_dir"/ 2>/dev/null || {
      rm -rf "$target_dir"; [[ ! -e "$backup_dir" ]] || mv "$backup_dir" "$target_dir"
      rm -rf "$stage_root"; return 5
    }
  elif ! mv "$pkg_dir" "$target_dir"; then
    [[ ! -e "$backup_dir" ]] || mv "$backup_dir" "$target_dir"
    rm -rf "$stage_root"; return 5
  fi
  if verify_and_save "$target_dir/ai-migration" "$source_tag"; then
    rm -rf "$stage_root"; return 0
  fi
  rm -rf "$target_dir"
  [[ ! -e "$backup_dir" ]] || mv "$backup_dir" "$target_dir"
  rm -rf "$stage_root"; return 6
}

extract_and_verify() {
  local archive="$1" source_tag="$2" dest_root="$3" extract_dir extracted_bin
  mkdir -p "$dest_root" 2>/dev/null || return 5
  extract_dir=$(mktemp -d "$dest_root/.ai-migration-extract.XXXXXX") || return 5
  tar -xzf "$archive" -C "$extract_dir" || { rm -rf "$extract_dir"; return 5; }
  extracted_bin=$(find_in_dir "$extract_dir")
  [[ -n "$extracted_bin" ]] || { rm -rf "$extract_dir"; return 6; }
  place_and_verify "$extract_dir" "$(dirname "$extracted_bin")" "$dest_root" "$source_tag"
}

install_dir_to_opt() {
  local src_dir="$1" src_bin pkg_dir pkg_name opt_real stage_dir
  src_bin=$(find_in_dir "$src_dir")
  [[ -n "$src_bin" ]] || return 6
  pkg_dir=$(cd "$(dirname "$src_bin")" && pwd)
  pkg_name=$(basename "$pkg_dir")
  mkdir -p "$OPT_TOOLS_DIR" 2>/dev/null || return 5
  opt_real=$(cd "$OPT_TOOLS_DIR" && pwd)
  if [[ "$pkg_dir" == "$opt_real/$pkg_name" ]]; then
    verify_and_save "$pkg_dir/ai-migration" "user"; return $?
  fi
  stage_dir=$(mktemp -d "$opt_real/.ai-migration-stage.XXXXXX") || return 5
  cp -a "$pkg_dir" "$stage_dir/$pkg_name" || { rm -rf "$stage_dir"; return 5; }
  place_and_verify "$stage_dir" "$stage_dir/$pkg_name" "$opt_real" "user"
}

# 1. 用户通过 --tool-dir 提供目录：保存到 /opt/kunpeng-migration/tools 并校验
if [[ -n "$TOOL_DIR" ]]; then
  install_dir_to_opt "$TOOL_DIR" && exit 0 || code=$?
  [[ "$code" -eq 5 ]] && fail_exit 5 "无法将工具包写入 $OPT_TOOLS_DIR: $TOOL_DIR"
  fail_exit 6 "指定的工具包目录无效或校验失败: $TOOL_DIR"
fi

# 2. 用户通过 --archive 提供压缩包：解压保存到 /opt/kunpeng-migration/tools 并校验
if [[ -n "$ARCHIVE" ]]; then
  [[ -f "$ARCHIVE" ]] || fail_exit 5 "找不到指定的压缩包: $ARCHIVE"
  extract_and_verify "$ARCHIVE" "archive" "$OPT_TOOLS_DIR" && exit 0 || code=$?
  [[ "$code" -eq 5 ]] && fail_exit 5 "工具包解压或写入 $OPT_TOOLS_DIR 失败: $ARCHIVE"
  fail_exit 6 "解压后的工具包校验失败: $ARCHIVE"
fi

# 3. 先查机器级登记表，再检查 /opt/kunpeng-migration/tools，最后检索工作目录 $WORK_DIR
REG_BIN=$(registry_bin)
if [[ -n "$REG_BIN" ]] && verify_and_save "$REG_BIN" "registry"; then
  exit 0
fi
OPT_BIN=$(find_in_dir "$OPT_TOOLS_DIR")
if [[ -n "$OPT_BIN" ]] && verify_and_save "$OPT_BIN" "opt_tools"; then
  exit 0
fi
EXISTING_BIN=$(find_in_dir "$WORK_DIR")
if [[ -n "$EXISTING_BIN" ]] && verify_and_save "$EXISTING_BIN" "work_dir"; then
  exit 0
fi

(( NO_DOWNLOAD == 0 )) || fail_exit 3 "本地未找到可用的 AI Migration Tool"

# 4. 从 assets/migration-tools.json 读取 download_url，下载并解压到 $WORK_DIR
DOWNLOAD_URL=$(grep -oE '"download_url"[[:space:]]*:[[:space:]]*"[^"]+"' "$TOOLS_JSON" 2>/dev/null \
  | head -n 1 | sed -E 's/.*"([^"]+)"$/\1/' || true)
[[ -n "$DOWNLOAD_URL" ]] || fail_exit 4 "未在 $TOOLS_JSON 中配置有效的 download_url"

ARCHIVE_NAME=$(basename "${DOWNLOAD_URL%%\?*}")
DEST_ARCHIVE="$WORK_DIR/downloads/${ARCHIVE_NAME//%20/ }"
if command -v curl >/dev/null 2>&1; then
  curl -fL --retry 2 --connect-timeout 30 "$DOWNLOAD_URL" -o "$DEST_ARCHIVE" \
    || fail_exit 4 "默认直链下载失败: $DOWNLOAD_URL"
elif command -v wget >/dev/null 2>&1; then
  wget -q --tries=3 --timeout=30 -O "$DEST_ARCHIVE" "$DOWNLOAD_URL" \
    || fail_exit 4 "默认直链下载失败: $DOWNLOAD_URL"
else
  fail_exit 4 "系统未安装 curl 或 wget，无法自动下载工具包"
fi

extract_and_verify "$DEST_ARCHIVE" "download" "$WORK_DIR" && exit 0 || code=$?
[[ "$code" -eq 5 ]] && fail_exit 5 "下载的工具包解压失败: $DEST_ARCHIVE"
fail_exit 6 "下载的工具包校验失败（请确认当前环境为 Linux aarch64）"
