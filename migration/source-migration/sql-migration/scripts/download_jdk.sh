#!/usr/bin/env bash
# download_jdk.sh
# SQL 场景 JDK 准备：先查全局 TOOLS 手工上传区，再在 SQL 场景固定包仓复用；均无可用归档时按 JSON 中的固定地址下载。
# 共享归档位于 /opt/kunpeng-migration/source_migration/sql-migration/packages/。
# 每次任务的 jdk_path.txt 仍写入该任务自己的 $WORK_DIR/reports/。
# 下载失败时，日志会指明全局 TOOLS 目录的上传路径（手工上传唯一出口）。

set -euo pipefail

log()  { echo "[download_jdk] $*" >&2; }
warn() { echo "[download_jdk] WARN: $*" >&2; }
fail() { log "ERROR: $2"; exit "$1"; }

# --- 0. 前置校验 ---
[[ -n "${WORK_DIR:-}" ]] || fail 1 "环境变量 WORK_DIR 未设置"
[[ -d  "$WORK_DIR"    ]] || fail 1 "WORK_DIR 不是目录：$WORK_DIR"

for cmd in curl wget tar find stat python3; do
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
                    if isinstance(item, dict) and item.get("name") == "bisheng-jdk"), None)
    if package is None:
        raise ValueError("packages 中缺少 name 为 bisheng-jdk 的条目")
    for key in ("version", "arch", "file_name", "download_url", "entry", "min_bytes"):
        value = package[key]
        if not isinstance(value, (str, int)) or not str(value):
            raise ValueError("包声明缺少 " + key)
    if not package["download_url"].startswith("https://"):
        raise ValueError("download_url 必须使用 HTTPS")
    for key in ("version", "arch", "file_name", "download_url", "entry", "min_bytes"):
        print(package[key])
except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError) as error:
    print(error, file=sys.stderr)
    raise SystemExit(1)
PY
)
[[ "${#PACKAGE_META[@]}" -eq 6 ]] || fail 1 "读取 JDK JSON 声明失败或字段不完整：$MANIFEST"
JDK_VERSION="${PACKAGE_META[0]}"
JDK_ARCH="${PACKAGE_META[1]}"
ARCHIVE_NAME="${PACKAGE_META[2]}"
DOWNLOAD_URL="${PACKAGE_META[3]}"
MIN_PKG_BYTES="${PACKAGE_META[5]}"
TARGET="$PACKAGE_DIR/$ARCHIVE_NAME"
TOOLS_DIR="/opt/kunpeng-migration/tools"
TOOLS_ARCHIVE="$TOOLS_DIR/$ARCHIVE_NAME"
JDK_DIR="$PACKAGE_DIR/${ARCHIVE_NAME%.tar.gz}.expanded"
mkdir -p "$JDK_DIR"

upload_hint() {
    printf '请将完整原始包上传到全局 TOOLS 目录：%s。' "$TOOLS_ARCHIVE"
}

archive_is_usable() {
    local path="$1" size
    [[ -f "$path" && ! -L "$path" ]] || return 1
    size=$(stat -c%s "$path" 2>/dev/null || stat -f%z "$path" 2>/dev/null || echo 0)
    [[ "$size" -ge "$MIN_PKG_BYTES" ]]
}

# 只检查固定包仓中当前 JSON 声明对应的展开目录，不扫描系统目录或任务目录。
locate_existing_jdk() {
    local report_file="$REPORT_DIR/jdk_path.txt"
    if [[ -f "$report_file" ]]; then
        local recorded_home
        recorded_home=$(grep -E '^JAVA_HOME=' "$report_file" 2>/dev/null | head -1 | cut -d= -f2- || true)
        case "$recorded_home" in
            "$JDK_DIR"/*)
                if [[ -x "$recorded_home/bin/javac" ]]; then
                    echo "$recorded_home/bin/javac"
                    return 0
                fi
                ;;
        esac
    fi

    local found_javac
    found_javac=$(find "$JDK_DIR" -type f -name "javac" -perm -111 2>/dev/null | head -1 || true)
    if [[ -n "$found_javac" && -x "$found_javac" ]]; then
        echo "$found_javac"
        return 0
    fi
    return 1
}

# 校验定位到的 javac 并写 jdk_path.txt；版本不满足时返回 1 让外层继续下载。
write_jdk_path() {
    local javac_path="$1"
    local java_home
    java_home=$(dirname "$(dirname "$javac_path")")

    local java_cmd="${java_home}/bin/java"
    if [[ ! -x "$java_cmd" ]]; then
        warn "定位到的 JDK 缺少 bin/java：$java_home，继续下载"
        return 1
    fi

    local version_output version major
    version_output=$("${java_cmd}" -version 2>&1 | head -1 || true)
    version=$(echo "$version_output" | awk -F '"' '{print $2}')
    major=$(echo "${version}" | cut -d'.' -f1)
    if [[ -z "$major" || "$major" -lt 21 ]]; then
        warn "定位到的 JDK 版本不满足 >=21（${version:-未知}），继续下载"
        return 1
    fi
    log "定位到可用 JDK：$java_home（版本 $version）"

    local path_file="$REPORT_DIR/jdk_path.txt"
    printf 'JAVA_HOME=%s\nJAVA_BIN=%s\nJAVA_VERSION=%s\n' \
        "$java_home" "${java_home}/bin/java" "${version}" > "$path_file" \
        || fail 7 "写入 $path_file 失败（检查目录权限/磁盘空间）"

    echo "JAVA_HOME=$java_home"
    cat <<EOF
{
  "java_home": "${java_home}",
  "java_bin": "${java_home}/bin/java",
  "java_version": "${version}",
  "located": true,
  "success": true
}
EOF
    log "已定位 JDK（未下载）：javac=${javac_path}"
    log "路径已写入：$path_file"
    exit 0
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
    EXISTING_JAVAC="$(locate_existing_jdk || true)"
    if [[ -n "$EXISTING_JAVAC" ]]; then
        echo "[tools-lookup] TOOLS 命中，包仓解压成果可用，直接复用" >&2
        write_jdk_path "$EXISTING_JAVAC" || EXISTING_JAVAC=""
    fi
else
    EXISTING_JAVAC="$(locate_existing_jdk || true)"
    if [[ -n "$EXISTING_JAVAC" ]]; then
        write_jdk_path "$EXISTING_JAVAC" || EXISTING_JAVAC=""
    fi
fi

log "固定包仓中未找到可用 JDK，检查已下载归档：$TARGET"

# --- 2. 复用固定包仓归档；没有可用归档时按 JSON 固定地址下载 ---
if [[ "$TOOLS_HIT" == true ]]; then
    :
elif ! archive_is_usable "$TARGET"; then
    if [[ -e "$TARGET" ]]; then
        warn "固定包仓中的 JDK 归档不完整，将重新下载：$TARGET"
        rm -f "$TARGET"
    fi
    TARGET_PART="${TARGET}.part.$$"
    rm -f "$TARGET_PART"
    log "下载 SQL 场景毕昇 JDK ${JDK_VERSION}：$DOWNLOAD_URL"
    if ! curl -fL --proto '=https' --proto-redir '=https' --connect-timeout 10 --retry 1 \
            --max-time 600 --speed-limit 10240 --speed-time 30 \
            -o "$TARGET_PART" "$DOWNLOAD_URL"; then
        rm -f "$TARGET_PART"
        fail 3 "下载失败：$DOWNLOAD_URL；$(upload_hint)"
    fi
    if ! archive_is_usable "$TARGET_PART"; then
        rm -f "$TARGET_PART"
        fail 3 "下载文件不完整：$DOWNLOAD_URL；$(upload_hint)"
    fi
    mv "$TARGET_PART" "$TARGET"
else
    log "复用固定包仓中的 JDK 归档：$TARGET"
fi

# --- 3. 解压到固定包仓的版本目录 ---
log "解压到 $JDK_DIR"
rm -rf "$JDK_DIR" && mkdir -p "$JDK_DIR"
if ! tar -xzf "$TARGET" -C "$JDK_DIR"; then
    fail 4 "解压失败：$TARGET；$(upload_hint)"
fi

# --- 4. 定位 JDK ---
JDK_HOME=$(find "$JDK_DIR" -maxdepth 2 -name "bin" -type d 2>/dev/null | head -1 || true)
if [ -z "${JDK_HOME}" ]; then
    fail 5 "解压后未找到 JDK bin 目录"
fi

JDK_HOME=$(dirname "${JDK_HOME}")
log "找到 JDK: ${JDK_HOME}"

# --- 5. 验证 Java 版本 ---
JAVA_CMD="${JDK_HOME}/bin/java"
if [ ! -f "${JAVA_CMD}" ]; then
    fail 5 "未找到 java 命令: ${JAVA_CMD}"
fi

JAVA_VERSION_OUTPUT=$("${JAVA_CMD}" -version 2>&1 | head -1 || true)
JAVA_VERSION=$(echo "${JAVA_VERSION_OUTPUT}" | awk -F '"' '{print $2}')
log "Java 版本: ${JAVA_VERSION_OUTPUT}"

# 校验版本 >= 21
JDK_MAJOR_VERSION=$(echo "${JAVA_VERSION}" | cut -d'.' -f1)
if [[ "$JDK_MAJOR_VERSION" -lt 21 ]]; then
    fail 6 "Java 版本 ${JAVA_VERSION} 低于 21，不满足要求"
fi

# --- 6. 持久化路径 ---
PATH_FILE="$REPORT_DIR/jdk_path.txt"

if ! printf 'JAVA_HOME=%s\nJAVA_BIN=%s\nJAVA_VERSION=%s\n' \
    "$JDK_HOME" "$JDK_HOME/bin/java" "$JAVA_VERSION" \
    > "$PATH_FILE"; then
  fail 7 "写入 $PATH_FILE 失败（检查目录权限/磁盘空间）"
fi

# 结果输出（JSON）
echo "JAVA_HOME=$JDK_HOME"
log "成功：JAVA_HOME=$JDK_HOME"
log "路径已写入：$PATH_FILE"

# 同时输出 JSON 格式结果
cat <<EOF
{
  "java_home": "${JDK_HOME}",
  "java_bin": "${JDK_HOME}/bin/java",
  "java_version": "${JAVA_VERSION}",
  "success": true
}
EOF
