#!/usr/bin/env bash
# download_devkit.sh
# SQL 场景 DevKit 准备：先查全局 TOOLS 手工上传区，再查 SQL 场景固定包仓；均无可用归档时按 JSON 下载。
# 包仓：/opt/kunpeng-migration/source_migration/sql-migration/packages/
# 任务报告仍写入 $WORK_DIR/reports/devkit_path.txt。
# 压缩包结构兼容（新旧两种）：旧版 jar 位于 <根>/sql_analysis/，config/ 与内嵌 jre/ 同在
# 该目录；新版 jar 位于 <根>/command/source_migration/sql_migration_sql_analysis/，config/
# 与 jre/ 随 jar 同目录。ai-migration 启动器两种结构均位于解压根目录，工具根目录按其
# 位置反推（见 find_ai_migration_dir）。
# 下载失败时，日志会指明全局 TOOLS 目录的上传路径（手工上传唯一出口）。

set -euo pipefail

log()  { echo "[download_devkit] $*" >&2; }
warn() { echo "[download_devkit] WARN: $*" >&2; }
fail() { log "ERROR: $2"; exit "$1"; }

# --- 0. 前置校验 ---
[[ -n "${WORK_DIR:-}" ]] || fail 1 "环境变量 WORK_DIR 未设置"
[[ -d  "$WORK_DIR"    ]] || fail 1 "WORK_DIR 不是目录：$WORK_DIR"

for cmd in tar find stat python3; do
  command -v "$cmd" >/dev/null 2>&1 || fail 1 "缺少依赖命令：$cmd"
done

REPORT_DIR="$WORK_DIR/reports"
LOG_DIR="$WORK_DIR/logs"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SCENE_ROOT="/opt/kunpeng-migration/source_migration/sql-migration"
PACKAGE_DIR="$SCENE_ROOT/packages"
MANIFEST="$SCRIPT_DIR/../assets/migration-plan-tool.json"
mkdir -p "$PACKAGE_DIR" "$REPORT_DIR" "$LOG_DIR"

PACKAGE_META=()
mapfile -t PACKAGE_META < <(MANIFEST="$MANIFEST" python3 - <<'PY'
import json, os, sys
try:
    with open(os.environ["MANIFEST"], encoding="utf-8") as stream:
        data = json.load(stream)
    if data.get("schema_version") != "1.0" or data.get("scene") != "sql-migration":
        raise ValueError("schema_version 或 scene 不匹配")
    packages = data.get("packages")
    if not isinstance(packages, list):
        raise ValueError("packages 必须为数组")
    package = next((item for item in packages
                    if isinstance(item, dict) and item.get("name") == "ai-migration"), None)
    if package is None:
        raise ValueError("packages 中缺少 name 为 ai-migration 的条目")
    for key in ("version", "file_name", "download_url", "min_bytes"):
        value = package[key]
        if not isinstance(value, (str, int)) or not str(value):
            raise ValueError("包声明缺少 " + key)
    if not package["download_url"].startswith("https://"):
        raise ValueError("download_url 必须使用 HTTPS")
    print(package["version"])
    print(package["file_name"])
    print(package["download_url"])
    print(package["min_bytes"])
except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError) as error:
    print(error, file=sys.stderr)
    raise SystemExit(1)
PY
)
[[ "${#PACKAGE_META[@]}" -eq 4 ]] || fail 1 "读取 DevKit JSON 声明失败或字段不完整：$MANIFEST"
DEVKIT_VERSION="${PACKAGE_META[0]}"
ARCHIVE_NAME="${PACKAGE_META[1]}"
DOWNLOAD_URL="${PACKAGE_META[2]}"
MIN_PKG_BYTES="${PACKAGE_META[3]}"
[[ "$ARCHIVE_NAME" == *.tar.gz ]] || fail 1 "DevKit file_name 必须是 .tar.gz：$ARCHIVE_NAME"
DEVKIT_DIR="$PACKAGE_DIR/${ARCHIVE_NAME%.tar.gz}"

# 从目录（通常是 jar 所在目录）向上查找含 ai-migration 二进制的祖先目录（最多 4 层），
# 兼容新旧两种压缩包结构：旧版 jar 位于 <根>/sql_analysis/（上跳 1 层命中）；
# 新版位于 <根>/command/source_migration/sql_migration_sql_analysis/（上跳 3 层命中）。
# 找到则打印该祖先目录（返回 0）；未找到返回 1。
find_ai_migration_dir() {
    local dir="$1"
    for _ in 1 2 3 4; do
        dir=$(dirname "$dir")
        if [[ -f "$dir/ai-migration" ]]; then
            echo "$dir"
            return 0
        fi
    done
    return 1
}

# 只在 JSON 声明对应的固定包目录内查找，不扫描其他系统目录或任务目录。
locate_existing_devkit() {
    [[ -d "$DEVKIT_DIR" ]] || return 1
    local found_jar
    found_jar=$(find "$DEVKIT_DIR" -type f -name "sql-analysis-*.jar" -print -quit 2>/dev/null || true)
    [[ -n "$found_jar" && -f "$DEVKIT_DIR/ai-migration" ]] || return 1
    echo "$found_jar"
    return 0
}

# 校验找到的 jar 并写 devkit_path.txt
write_devkit_path() {
    local jar_file="$1"
    local jar_dir
    jar_dir=$(dirname "$jar_file")

    # DevKit 工具根目录 = ai-migration 所在目录（自 jar 所在目录向上查找，兼容
    # 新旧两种压缩包结构）。需在 jar_dir 被 config 回退逻辑修改之前提前固定。
    local devkit_root
    if ! devkit_root=$(find_ai_migration_dir "$jar_dir"); then
        devkit_root=$(dirname "$jar_dir")
    fi

    # 定位 config 目录
    local config_dir="${jar_dir}/config"
    if [[ ! -d "$config_dir" ]]; then
        local parent_dir="$devkit_root"
        if [[ -d "${parent_dir}/config" ]]; then
            config_dir="${parent_dir}/config"
            jar_dir="$parent_dir"
        else
            fail 6 "config 目录不存在（jar=${jar_file}）"
        fi
    fi

    # 校验配置文件
    local required_configs=(
        "DefaultValuePattern.json"
        "sqlAnalysisSettingsConfig.json"
        "sqlKeywordsConfig.json"
        "sqlSeparatorConfig.json"
        "SqlValueReplaceRuleConfig.json"
        "typeConverterDefaultValue.json"
    )
    local missing_configs=()
    for cfg in "${required_configs[@]}"; do
        [[ -f "${config_dir}/${cfg}" ]] || missing_configs+=("$cfg")
    done
    if [[ ${#missing_configs[@]} -gt 0 ]]; then
        warn "以下配置文件缺失: ${missing_configs[*]}"
    fi

    # 定位 Java（jar 同目录或上级目录；其次系统 PATH）
    # DevKit 内嵌 JDK 时，java 通常位于 jar 同级的 bin/java 或 jar 上级的 bin/java
    local java_home_result=""
    local java_bin
    java_bin=$(find "$jar_dir" "$jar_dir/.." -maxdepth 3 -type f -name "java" 2>/dev/null | head -1 || true)
    if [[ -n "$java_bin" ]]; then
        java_home_result=$(dirname "$(dirname "$java_bin")")
        log "找到内嵌 Java：$java_home_result（来自 $java_bin）"
    else
        local path_java
        path_java=$(command -v java 2>/dev/null || true)
        if [[ -n "$path_java" ]]; then
            java_home_result=$(dirname "$(dirname "$(readlink -f "$path_java")")")
            log "使用系统 Java：$java_home_result"
        fi
    fi

    local config_complete="true"
    [[ ${#missing_configs[@]} -eq 0 ]] || config_complete="false"

    # 定位 ai-migration 二进制：launcher 位于 devkit_root 下（即 jar 所在
    # sql_analysis 目录的上级）。locate_existing_devkit 已用相同算法预校验过；
    # 这里再次校验文件存在并 chmod +x，缺失时回退 ABSOLUTE 模式。
    local ai_migration_path="${devkit_root}/ai-migration"
    if [[ -f "$ai_migration_path" ]]; then
        chmod +x "$ai_migration_path" 2>/dev/null || warn "chmod +x $ai_migration_path 失败"
    else
        ai_migration_path=""
        warn "未找到 ai-migration 二进制（devkit_root=${devkit_root}），finalize 入口将回退 ABSOLUTE 模式"
    fi

    # 写 devkit_path.txt
    local path_file="$REPORT_DIR/devkit_path.txt"
    printf 'DEVKIT_TOOL_PATH=%s\nJAR_FILE=%s\nCONFIG_DIR=%s\nCONFIG_COMPLETE=%s\nMISSING_CONFIGS=%s\nJAVA_HOME=%s\nAI_MIGRATION=%s\n' \
        "$jar_dir" "$jar_file" "$config_dir" "$config_complete" "${missing_configs[*]:-none}" "${java_home_result:-none}" "${ai_migration_path:-none}" \
        > "$path_file" || fail 7 "写入 $path_file 失败"

    # 输出 JSON
    local java_home_json
    if [[ -n "$java_home_result" ]]; then
        java_home_json="\"$java_home_result\""
    else
        java_home_json="null"
    fi
    cat <<EOF
{
  "devkit_tool_path": "${jar_dir}",
  "jar_file": "${jar_file}",
  "config_dir": "${config_dir}",
  "config_complete": ${config_complete},
  "missing_configs": [$(IFS=,; echo "${missing_configs[*]:-}" | sed 's/,/","/g; s/^/"/; s/$/"/' | sed 's/""//g')],
  "java_home": ${java_home_json}
}
EOF
    log "已定位 DevKit（未下载）：jar=${jar_file}"
    log "路径已写入：$path_file"
    exit 0
}

# --- 2. 归档可用性判定与路径声明 ---
TARGET="$PACKAGE_DIR/$ARCHIVE_NAME"
TOOLS_DIR="/opt/kunpeng-migration/tools"
TOOLS_ARCHIVE="$TOOLS_DIR/$ARCHIVE_NAME"
UPLOAD_HINT="请将完整原始包上传到全局 TOOLS 目录：$TOOLS_ARCHIVE"
archive_is_usable() {
    local path="$1" size
    [[ -f "$path" && ! -L "$path" ]] || return 1
    size=$(stat -c%s "$path" 2>/dev/null || stat -f%z "$path" 2>/dev/null || echo 0)
    [[ "$size" -ge "$MIN_PKG_BYTES" ]]
}

# --- 2a. 全局 TOOLS 归档检查（用户手工上传区，只读；目录不存在时安静跳过） ---
TOOLS_HIT=false
if [[ ! -d "$TOOLS_DIR" ]]; then
    echo "[tools-lookup] 全局 TOOLS 目录不存在，跳过: $TOOLS_DIR" >&2
elif archive_is_usable "$TOOLS_ARCHIVE"; then
    echo "[tools-lookup] TOOLS 命中，优先使用全局工具包: $TOOLS_ARCHIVE" >&2
    TARGET="$TOOLS_ARCHIVE"
    TOOLS_HIT=true
elif [[ -e "$TOOLS_ARCHIVE" || -L "$TOOLS_ARCHIVE" ]]; then
    echo "[tools-lookup] WARN: TOOLS 中的归档不可用（小于 ${MIN_PKG_BYTES} 字节或非普通文件），视为未命中: $TOOLS_ARCHIVE" >&2
else
    echo "[tools-lookup] TOOLS 目录中未找到 $ARCHIVE_NAME，继续固定包仓查找: $TOOLS_ARCHIVE" >&2
fi

# ---- 1b. 解压成果复用：TOOLS 检查先行；命中且成果有效时直接复用，不重复解压 ----
if [[ "$TOOLS_HIT" == "true" ]]; then
    EXISTING_JAR="$(locate_existing_devkit || true)"
    if [[ -n "$EXISTING_JAR" ]]; then
        echo "[tools-lookup] TOOLS 命中，包仓解压成果可用，直接复用" >&2
        write_devkit_path "$EXISTING_JAR"
    fi
else
    EXISTING_JAR="$(locate_existing_devkit || true)"
    if [[ -n "$EXISTING_JAR" ]]; then
        write_devkit_path "$EXISTING_JAR"
    fi
fi

# --- 2b. 归档获取：TOOLS 命中用 TOOLS 归档；未命中走 固定包仓归档 → JSON 下载 ---
if [[ "$TOOLS_HIT" == true ]]; then
    :
elif ! archive_is_usable "$TARGET"; then
    if [[ -e "$TARGET" ]]; then
        warn "固定包仓中的归档不完整，将重新下载：$TARGET"
        rm -f "$TARGET"
    fi
    command -v curl >/dev/null 2>&1 || fail 3 "缺少依赖命令 curl；$UPLOAD_HINT"
    TARGET_PART="${TARGET}.part.$$"
    rm -f "$TARGET_PART"
    log "下载 SQL 场景 DevKit ${DEVKIT_VERSION}：$DOWNLOAD_URL"
    if ! curl -fL --proto '=https' --proto-redir '=https' --connect-timeout 10 --retry 1 \
            --max-time 600 --speed-limit 10240 --speed-time 30 \
            -o "$TARGET_PART" "$DOWNLOAD_URL"; then
        rm -f "$TARGET_PART"
        fail 3 "下载失败：$DOWNLOAD_URL；$UPLOAD_HINT"
    fi
    if ! archive_is_usable "$TARGET_PART"; then
        rm -f "$TARGET_PART"
        fail 3 "下载文件不完整；$UPLOAD_HINT"
    fi
    mv "$TARGET_PART" "$TARGET"
else
    log "复用固定包仓中的 DevKit 归档：$TARGET"
fi

# --- 3. 解压到固定包仓，供后续 SQL 任务共享 ---
rm -rf "$DEVKIT_DIR"
mkdir -p "$PACKAGE_DIR"
if ! tar -xzf "$TARGET" -C "$PACKAGE_DIR"; then
    fail 4 "解压失败：$TARGET；请检查归档或重新上传到固定路径"
fi
log "解压完成：$DEVKIT_DIR"

# --- 3. 定位 sql-analysis-*.jar ---
JAR_FILE=$(find "$DEVKIT_DIR" -type f -name "sql-analysis-*.jar" 2>/dev/null | head -1 || true)
[[ -n "$JAR_FILE" ]] || fail 5 "解压后未找到 sql-analysis-*.jar 文件"

JAR_DIR=$(dirname "$JAR_FILE")
# DevKit 工具根目录 = ai-migration 所在目录（自 jar 所在目录向上查找，兼容
# 新旧两种压缩包结构）。需在 JAR_DIR 被 config 回退逻辑修改之前提前固定。
if ! DEVKIT_ROOT=$(find_ai_migration_dir "$JAR_DIR"); then
    DEVKIT_ROOT=$(dirname "$JAR_DIR")
fi
log "找到 jar 文件: $JAR_FILE"

# --- 4. 定位 Java（若包内含 JDK）---
JAVA_HOME_RESULT=""
JAVA_BIN=$(find "$DEVKIT_DIR" -type f -name "java" 2>/dev/null | head -1 || true)
if [ -n "$JAVA_BIN" ]; then
    # java 的典型路径：.../bin/java，JAVA_HOME 取 bin 的上级目录
    JAVA_HOME_RESULT=$(dirname "$(dirname "$JAVA_BIN")")
    log "找到内嵌 JDK：$JAVA_HOME_RESULT"
fi

# --- 5. 校验 config 目录和配置文件 ---
CONFIG_DIR="${JAR_DIR}/config"
if [ ! -d "${CONFIG_DIR}" ]; then
    PARENT_DIR=$(dirname "${JAR_DIR}")
    if [ -d "${PARENT_DIR}/config" ]; then
        CONFIG_DIR="${PARENT_DIR}/config"
        JAR_DIR="${PARENT_DIR}"
        log "在上级目录找到 config 目录"
    else
        fail 6 "config 目录不存在"
    fi
fi

REQUIRED_CONFIGS=(
    "DefaultValuePattern.json"
    "sqlAnalysisSettingsConfig.json"
    "sqlKeywordsConfig.json"
    "sqlSeparatorConfig.json"
    "SqlValueReplaceRuleConfig.json"
    "typeConverterDefaultValue.json"
)

MISSING_CONFIGS=()
for config in "${REQUIRED_CONFIGS[@]}"; do
    if [ ! -f "${CONFIG_DIR}/${config}" ]; then
        MISSING_CONFIGS+=("${config}")
    fi
done

if [ ${#MISSING_CONFIGS[@]} -gt 0 ]; then
    warn "以下配置文件缺失: ${MISSING_CONFIGS[*]}"
fi

# --- 6. 持久化路径 ---
PATH_FILE="$REPORT_DIR/devkit_path.txt"
CONFIG_COMPLETE=$(if [ ${#MISSING_CONFIGS[@]} -eq 0 ]; then echo "true"; else echo "false"; fi)

# 定位 ai-migration 二进制：launcher 位于 DEVKIT_ROOT 下（即 jar 所在
# sql_analysis 目录的上级）。chmod +x 确保 launcher 可执行。
# .pyc 文件按目录结构摆放在 launcher 同级目录下（sql_migration.pyc、stages/*.pyc、
# tools/*.pyc、common/*.pyc 等），launcher 启动 Python 解释器执行对应 .pyc。
AI_MIGRATION_PATH="${DEVKIT_ROOT}/ai-migration"
if [[ -f "$AI_MIGRATION_PATH" ]]; then
    chmod +x "$AI_MIGRATION_PATH" 2>/dev/null || warn "chmod +x $AI_MIGRATION_PATH 失败"
else
    AI_MIGRATION_PATH=""
    warn "未找到 ai-migration 二进制（devkit_root=${DEVKIT_ROOT}），finalize 入口将回退 ABSOLUTE 模式"
fi

if ! printf 'DEVKIT_TOOL_PATH=%s\nJAR_FILE=%s\nCONFIG_DIR=%s\nCONFIG_COMPLETE=%s\nMISSING_CONFIGS=%s\nJAVA_HOME=%s\nAI_MIGRATION=%s\n' \
    "$JAR_DIR" "$JAR_FILE" "$CONFIG_DIR" "$CONFIG_COMPLETE" "${MISSING_CONFIGS[*]:-none}" "${JAVA_HOME_RESULT:-none}" "${AI_MIGRATION_PATH:-none}" \
    > "$PATH_FILE"; then
  fail 7 "写入 $PATH_FILE 失败（检查目录权限/磁盘空间）"
fi

# 结果输出（JSON）
echo "DEVKIT_TOOL_PATH=$JAR_DIR"
[ -n "$JAVA_HOME_RESULT" ] && echo "JAVA_HOME=$JAVA_HOME_RESULT"
[ -n "$AI_MIGRATION_PATH" ] && echo "AI_MIGRATION=$AI_MIGRATION_PATH"
log "成功：DEVKIT_TOOL_PATH=$JAR_DIR"
log "路径已写入：$PATH_FILE"

# 同时输出 JSON 格式结果
JAVA_HOME_JSON=$(if [ -n "$JAVA_HOME_RESULT" ]; then echo "\"$JAVA_HOME_RESULT\""; else echo "null"; fi)
AI_MIGRATION_JSON=$(if [ -n "$AI_MIGRATION_PATH" ]; then echo "\"$AI_MIGRATION_PATH\""; else echo "null"; fi)
cat <<EOF
{
  "devkit_tool_path": "${JAR_DIR}",
  "jar_file": "${JAR_FILE}",
  "config_dir": "${CONFIG_DIR}",
  "config_complete": ${CONFIG_COMPLETE},
  "missing_configs": [$(IFS=,; echo "${MISSING_CONFIGS[*]:-}" | sed 's/,/","/g; s/^/"/; s/$/"/' | sed 's/""//g')],
  "java_home": ${JAVA_HOME_JSON},
  "ai_migration": ${AI_MIGRATION_JSON}
}
EOF
