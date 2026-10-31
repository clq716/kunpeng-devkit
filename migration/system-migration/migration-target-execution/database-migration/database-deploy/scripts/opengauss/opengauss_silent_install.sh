#!/bin/bash
#==============================================================================
# openGauss 企业版静默安装脚本 (ARM / 鲲鹏架构)
# 适用安装包 : openGauss-All-<ver>-<OS>-aarch64.tar.gz (7.x 企业版 all 包, 内含 openGauss-OM-*/Server/CM 子包;
#              旧命名 openGauss-<ver>-openEuler-64bit-all.tar.gz 亦可识别)
# 安装方式   : 解压 all 包与 OM 包 -> gs_preinstall 前置(root) -> gs_install 静默安装(omm 用户)
# 模板       : assets/opengauss/opengauss_silent.xml (envsubst 渲染, 默认自动定位)
# 脚本职责   : 解压/SHA256校验/渲染cluster_config.xml/gs_preinstall/gs_install/集群状态与SQL验证（含密码操作）
# Agent 职责 : 确认防火墙关闭、systemd服务注册（见 references/opengauss-deploy-guide.md）
# 固化脚本   : 仅通过命令行参数控制安装行为
# 执行模型   : root 入口；gs_preinstall 以 root 执行，gs_install 与数据库进程由脚本自动 su 切换至 omm 用户
#==============================================================================
set -euo pipefail

MIGRATION_WORK_DIR="${MIGRATION_WORK_DIR:-}"
if [ -n "$MIGRATION_WORK_DIR" ]; then
    DATABASE_WORK_DIR="$MIGRATION_WORK_DIR/database"
else
    DATABASE_WORK_DIR="${DATABASE_WORK_DIR:-}"
fi

#==================== 默认参数 ====================
INSTALL_PATH="/opt/huawei"; DATA_PATH=""
GAUSSDB_APP_PATH=""; GAUSSDB_TOOL_PATH=""; GAUSSDB_LOG_PATH=""; TMP_MPPDB_PATH=""; CORE_PATH=""
XML_TEMPLATE=""; ENV_CONF=""; PACKAGE=""
LOG_DIR="${DATABASE_WORK_DIR:+$DATABASE_WORK_DIR/logs}"
DB_OS_USER="omm"; DB_OS_GROUP="dbgrp"            # 数据库专属 OS 用户/组（gs_install 必须以 omm 执行）
INSTANCE_NAME="dbCluster"; DB_PASS=""; _CLI_DB_PASS=""
PORT_NUM=15400
GAUSS_LOCALE="en_US.utf8"                       # 区域设置（决定数据库编码，en_US.utf8 即 UTF8）
NODE_NAME=""; BACK_IP=""
EXTRACT_BASE_DIR="${DATABASE_WORK_DIR:+$DATABASE_WORK_DIR/tmp/opengauss}"
CMD_TIMEOUT=1800
TIMESTAMP="$(date +%Y%m%d_%H%M%S)"

# 运行时变量
EXTRACT_DIR=""; GS_PREINSTALL_BIN=""; RESPONSE_XML=""

#==================== 工具函数 ====================
log_info()  { echo "[$(date '+%F %T')] [INFO ] $*"; }
log_warn()  { echo "[$(date '+%F %T')] [WARN ] $*" >&2; }
log_error() { echo "[$(date '+%F %T')] [ERROR] $*" >&2; }
die() { log_error "$*"; exit 1; }
ensure_runtime_dir() {
    local path="$1" label="$2" root actual
    [ -n "$path" ] || die "$label 未设置；系统迁移必须使用 MIGRATION_WORK_DIR/database 下的运行目录"
    mkdir -p "$path" || die "无法创建 $label: $path"
    if [ -n "$MIGRATION_WORK_DIR" ]; then
        case "$MIGRATION_WORK_DIR" in /*) ;; *) die "MIGRATION_WORK_DIR 必须是绝对路径" ;; esac
        mkdir -p "$MIGRATION_WORK_DIR" "$DATABASE_WORK_DIR"
        root=$(cd "$DATABASE_WORK_DIR" && pwd -P)
        actual=$(cd "$path" && pwd -P)
        case "$actual/" in "$root/"*) ;; *) die "$label 必须位于 $root 下: $actual" ;; esac
    fi
}
require_cmd() { command -v "$1" >/dev/null 2>&1 || die "缺少必要命令: $1"; }
run_as_root() { if [ "$(id -u)" -eq 0 ]; then "$@"; else sudo -n "$@"; fi; }
# 以数据库专属 OS 用户执行 gs_install/gs_om/gsql（gs_preinstall 之外的全部数据库操作均不允许 root）
run_as_db_user() {
    local _user="$DB_OS_USER"
    [ -n "$_user" ] || die "DB_OS_USER 未设置"
    if [ "$(id -un)" = "$_user" ]; then "$@"; else su - "$_user" -s /bin/bash -c "$(printf '%q ' "$@")"; fi
}
# openGauss 初始密码策略：8-16位，至少包含大写/小写/数字/特殊字符中的三类；
# 禁用引号、反斜杠与空白字符（既为注入安全，也规避官方安装器交互限制）
validate_password() {
    local pwd=$1 kinds=0 rest
    [ ${#pwd} -ge 8 ]  || die "密码长度不能小于8"
    [ ${#pwd} -le 16 ] || die "密码长度不能大于16"
    if echo "$pwd" | grep -q '[A-Z]'; then kinds=$((kinds+1)); fi
    if echo "$pwd" | grep -q '[a-z]'; then kinds=$((kinds+1)); fi
    if echo "$pwd" | grep -q '[0-9]'; then kinds=$((kinds+1)); fi
    if printf '%s' "$pwd" | grep -q '[^a-zA-Z0-9]'; then kinds=$((kinds+1)); fi
    [ "$kinds" -ge 3 ] || die "密码必须至少包含大写字母/小写字母/数字/特殊字符中的三类"
    # 仅允许可打印字符（不含空格），并禁用引号、反斜杠等注入敏感字符
    rest=$(printf '%s' "$pwd" | tr -d '!-~')
    [ -z "$rest" ] || die "密码含空格或非法字符"
    case "$pwd" in
        *[\'\"]*|*[\`]*|*[\\]*)
            die "密码含非法特殊字符（禁用引号与反斜杠；特殊字符建议仅使用 ~!@#%^&*()-_=+|[]{}:,<.>/?）" ;;
    esac
    unset pwd rest
}
# gs_preinstall 通过 pssh 连接本机，需 root 对本机 ssh 免密（自动配置，幂等）
ensure_root_ssh_trust() {
    local ssh_opt="-o BatchMode=yes -o StrictHostKeyChecking=no -o ConnectTimeout=5"
    if ssh $ssh_opt "root@${NODE_NAME}" true >/dev/null 2>&1; then
        return 0
    fi
    log_info "配置 root 本机 ssh 免密（gs_preinstall pssh 依赖）"
    local ssh_dir auth_keys pub_key
    ssh_dir="${HOME}/.ssh"
    mkdir -p "$ssh_dir"
    chmod 700 "$ssh_dir"
    auth_keys="${ssh_dir}/authorized_keys"
    [ -f "${ssh_dir}/id_rsa" ] || ssh-keygen -t rsa -N "" -f "${ssh_dir}/id_rsa" -q
    pub_key="$(cut -d' ' -f2 "${ssh_dir}/id_rsa.pub" 2>/dev/null || true)"
    if [ -n "$pub_key" ] && ! grep -qF "$pub_key" "$auth_keys" 2>/dev/null; then
        echo "# opengauss-migration-trust" >> "$auth_keys"
        cat "${ssh_dir}/id_rsa.pub" >> "$auth_keys"
    fi
    [ -f "$auth_keys" ] && chmod 600 "$auth_keys"
    ssh $ssh_opt "root@${NODE_NAME}" true >/dev/null 2>&1 \
        || die "root 本机 ssh 免密配置失败，请人工配置 root@${NODE_NAME} 免密后重试"
}

#==================== 参数解析 ====================
usage() {
    cat <<EOF
用法: $(basename "$0") [选项]
执行模型：以 root 身份运行；gs_preinstall 以 root 执行，gs_install 与数据库进程自动 su 切换至 $DB_OS_USER 用户

必选参数:
  --env-conf=FILE        环境配置文件路径 (install_env.conf)
  --package=FILE         openGauss 企业版 all 包路径 (openGauss-All-*.tar.gz 或旧命名 openGauss-*-64bit-all.tar.gz)

可选参数:
  --xml-template=FILE    cluster_config.xml 模板 (默认: 自动定位 assets/opengauss/opengauss_silent.xml)
  --extract-dir=DIR      解压临时目录        (默认: $MIGRATION_WORK_DIR/database/tmp/opengauss)
  --log-dir=DIR          日志输出目录        (默认: $MIGRATION_WORK_DIR/database/logs)
  --db-pass=PWD           初始用户密码（命令行优先于 env-conf 的 DB_PASSWORD；未提供时从 reference 文档兜底读取）
  -h, --help              显示本帮助

其余安装参数（INSTALL_PATH/DATA_PATH/PORT_NUM/NODE_NAME/BACK_IP 等）统一由 env-conf 提供
EOF
    exit 0
}
parse_args() {
    while [ $# -gt 0 ]; do
        case "$1" in
            --xml-template=*)   XML_TEMPLATE="${1#*=}" ;;
            --env-conf=*)       ENV_CONF="${1#*=}" ;;
            --package=*)        PACKAGE="${1#*=}" ;;
            --extract-dir=*)    EXTRACT_BASE_DIR="${1#*=}" ;;
            --log-dir=*)        LOG_DIR="${1#*=}" ;;
            --db-pass=*)        _CLI_DB_PASS="${1#*=}" ;;
            -h|--help)          usage ;;
            *) die "未知参数: $1" ;;
        esac
        shift
    done
}

#==================== 加载配置（命令行优先，env-conf 补全） ====================
load_env_conf() {
    [ -z "$ENV_CONF" ] && die "未指定 --env-conf 参数"
    [ -f "$ENV_CONF" ] || die "环境配置文件不存在: $ENV_CONF"
    log_info "加载环境配置: $ENV_CONF"
    # shellcheck disable=SC1090
    source "$ENV_CONF"
    # 命令行 --db-pass 优先于 env-conf 的 DB_PASSWORD
    [ -n "${_CLI_DB_PASS:-}" ] && DB_PASSWORD="$_CLI_DB_PASS"
    unset _CLI_DB_PASS
    DB_PASS="${DB_PASSWORD:-}"
    # 兜底：从 references/opengauss-deploy-guide.md 表格读取约定默认密码（不再硬编码到脚本）
    if [ -z "$DB_PASS" ]; then
        local ref_file; ref_file="$(cd "$(dirname "$0")/../../references" && pwd)/opengauss-deploy-guide.md"
        DB_PASS=$(grep -E '^\| `DB_PASSWORD`' "$ref_file" 2>/dev/null \
            | awk -F'|' '{print $4}' | sed -E 's/.*`([^`]+)`.*/\1/' | head -1)
        [ -n "$DB_PASS" ] || die "DB_PASSWORD 未提供且无法从 $ref_file 读取默认值"
        DB_PASSWORD="$DB_PASS"
        log_warn "DB_PASSWORD 未提供，使用 reference 文档中的默认值（建议生产环境显式指定）"
    fi
    validate_password "$DB_PASS"
    [ "$PORT_NUM" -gt 0 ] 2>/dev/null && [ "$PORT_NUM" -lt 65536 ] 2>/dev/null || die "端口取值非法: $PORT_NUM"
    # 派生 openGauss 各目录（官方约定：app/om/tmp/corefile 相互独立，不与数据目录耦合）
    GAUSSDB_APP_PATH="${GAUSSDB_APP_PATH:-$INSTALL_PATH/install/app}"
    GAUSSDB_TOOL_PATH="${GAUSSDB_TOOL_PATH:-$INSTALL_PATH/install/om}"
    GAUSSDB_LOG_PATH="${GAUSSDB_LOG_PATH:-$INSTALL_PATH/log}"
    TMP_MPPDB_PATH="${TMP_MPPDB_PATH:-$INSTALL_PATH/tmp}"
    CORE_PATH="${CORE_PATH:-$INSTALL_PATH/corefile}"
    DATA_PATH="${DATA_PATH:-$INSTALL_PATH/install/data/dn}"
}

#==================== 前置检查 ====================
preflight_check() {
    log_info "执行前置检查"
    [ "$(uname -m)" = "aarch64" ] || die "当前架构 $(uname -m) 非 aarch64，本脚本仅支持 ARM/鲲鹏"
    # gs_preinstall 仅支持 root 执行；gs_install 由脚本自动 su 切换 omm
    [ "$(id -u)" -eq 0 ] || die "本脚本必须以 root 身份执行（gs_preinstall 仅支持 root）"
    require_cmd tar; require_cmd bzip2; require_cmd python3; require_cmd sha256sum; require_cmd envsubst
    # 强制核对数据库必需运行库（glibc/libaio/ncurses/readline/zlib），任一缺失即环境检查不通过
    # 注：不直接将 ldconfig -p 管道给 grep -q（pipefail 下 grep -q 提前关闭管道可能引发 SIGPIPE 误报）
    local _entry _soname _name _missing_libs="" _ldconfig_cache
    _ldconfig_cache="$(ldconfig -p 2>/dev/null || true)"
    for _entry in libc.so.6:glibc libaio.so.1:libaio libncurses.so:ncurses libreadline.so:readline libz.so.1:zlib; do
        _soname="${_entry%%:*}"; _name="${_entry##*:}"
        printf '%s\n' "$_ldconfig_cache" | grep -F "$_soname" >/dev/null 2>&1 \
            || _missing_libs="$_missing_libs $_name"
    done
    [ -z "$_missing_libs" ] || die "缺少必需运行库:$_missing_libs"
    [ -n "$PACKAGE" ] && [ -f "$PACKAGE" ] || die "安装包不存在: ${PACKAGE:-未指定}"

    # openGauss 安装期间要求防火墙关闭（端口放行由阶段3初验后统一处理）
    if command -v systemctl >/dev/null 2>&1 && systemctl is-active --quiet firewalld 2>/dev/null; then
        die "firewalld 正在运行：openGauss 安装要求安装期间防火墙关闭，请先 systemctl stop firewalld"
    fi

    # 创建 omm:dbgrp（存在则跳过；gs_install 必须以 omm 执行）
    getent group "$DB_OS_GROUP" >/dev/null 2>&1 || { run_as_root groupadd "$DB_OS_GROUP"; log_info "创建用户组 $DB_OS_GROUP"; }
    getent passwd "$DB_OS_USER" >/dev/null 2>&1 || { run_as_root useradd -m -g "$DB_OS_GROUP" -s /bin/bash "$DB_OS_USER"; log_info "创建用户 $DB_OS_USER"; }
    # 用户已存在但不在目标组时补充组成员关系（gs_preinstall 要求 omm 属于 dbgrp）
    id -nG "$DB_OS_USER" 2>/dev/null | tr ' ' '\n' | grep -qxF "$DB_OS_GROUP" \
        || { run_as_root usermod -aG "$DB_OS_GROUP" "$DB_OS_USER"; log_info "补充组成员关系: $DB_OS_USER -> $DB_OS_GROUP"; }

    # 主机名与本机后端 IP（env-conf 可覆盖自动探测）
    NODE_NAME="${NODE_NAME:-$(hostname)}"
    BACK_IP="${BACK_IP:-$(hostname -I 2>/dev/null | awk '{print $1}')}"
    [ -n "$NODE_NAME" ] || die "无法探测主机名，请在 env-conf 指定 NODE_NAME"
    [ -n "$BACK_IP" ] || die "无法探测本机 IP，请在 env-conf 指定 BACK_IP"
    log_info "节点: $NODE_NAME  后端IP: $BACK_IP"

    # /etc/hosts 确保 hostname-IP 映射存在（缺失才追加）
    if ! grep -qF "${BACK_IP} ${NODE_NAME}" /etc/hosts 2>/dev/null; then
        echo "${BACK_IP} ${NODE_NAME}" >> /etc/hosts
        log_info "已追加 hosts 映射: ${BACK_IP} ${NODE_NAME}"
    fi

    # gs_preinstall 通过 pssh 连接本机，需 root 对本机 ssh 免密
    ensure_root_ssh_trust

    [ -n "$EXTRACT_BASE_DIR" ] || EXTRACT_BASE_DIR="${DATABASE_WORK_DIR:+$DATABASE_WORK_DIR/tmp/opengauss}"
    ensure_runtime_dir "$LOG_DIR" "日志目录"
    ensure_runtime_dir "$EXTRACT_BASE_DIR" "解压临时目录"
    [ -n "$MIGRATION_WORK_DIR" ] && {
        mkdir -p "$DATABASE_WORK_DIR/tmp"
        export TMPDIR="$DATABASE_WORK_DIR/tmp" TMP="$DATABASE_WORK_DIR/tmp" TEMP="$DATABASE_WORK_DIR/tmp"; }
    [ -n "$XML_TEMPLATE" ] || XML_TEMPLATE="$(cd "$(dirname "$0")/../../assets/opengauss" && pwd)/opengauss_silent.xml"

    # gs_install 以 omm 执行，日志目录与响应文件需 omm 可读写
    chown -R "$DB_OS_USER:$DB_OS_GROUP" "$LOG_DIR"
    log_info "前置检查通过"
}

#==================== 渲染 cluster_config.xml ====================
render_xml_template() {
    [ -f "$XML_TEMPLATE" ] || die "cluster_config.xml 模板不存在: $XML_TEMPLATE"
    RESPONSE_XML="$LOG_DIR/opengauss_cluster_config.xml"
    log_info "渲染响应文件: $XML_TEMPLATE -> $RESPONSE_XML"
    CLUSTER_NAME="$INSTANCE_NAME"
    export CLUSTER_NAME NODE_NAME BACK_IP DATA_PATH PORT_NUM \
           GAUSSDB_APP_PATH GAUSSDB_TOOL_PATH GAUSSDB_LOG_PATH TMP_MPPDB_PATH CORE_PATH
    envsubst < "$XML_TEMPLATE" > "$RESPONSE_XML"
    chmod 600 "$RESPONSE_XML"
    chown "$DB_OS_USER:$DB_OS_GROUP" "$RESPONSE_XML"
}

#==================== 解压 all 包与 OM 包，定位 gs_preinstall ====================
extract_package() {
    EXTRACT_DIR="$EXTRACT_BASE_DIR/opengauss_${TIMESTAMP}_$$"
    mkdir -p "$EXTRACT_DIR"
    log_info "解压安装包到目录: $EXTRACT_DIR"
    tar -xzf "$PACKAGE" -C "$EXTRACT_DIR" >> "$LOG_DIR/extract_${TIMESTAMP}.log" 2>&1 \
        || die "解压失败 (日志: $LOG_DIR/extract_${TIMESTAMP}.log)"

    # 定位 OM 子包（7.x 新命名 openGauss-OM-<ver>-*.tar.gz；旧命名 openGauss-<ver>-<OS>-64bit-om.tar.gz）
    local om_tarball om_sha256
    om_tarball=$(find "$EXTRACT_DIR" -maxdepth 2 -type f \( -iname "*-om.tar.gz" -o -iname "opengauss-om-*.tar.gz" \) | head -n 1)
    [ -n "$om_tarball" ] && [ -f "$om_tarball" ] || die "解压后未找到 OM 安装包 (openGauss-OM-*.tar.gz 或 *-om.tar.gz) (解压目录: $EXTRACT_DIR)"
    log_info "找到 OM 包: $om_tarball"

    # 内置 SHA256 完整性校验（all 包内含同名 .sha256 时）
    om_sha256="${om_tarball}.sha256"
    if [ -f "$om_sha256" ]; then
        (cd "$(dirname "$om_tarball")" && sha256sum -c "$(basename "$om_sha256")") >> "$LOG_DIR/extract_${TIMESTAMP}.log" 2>&1 \
            || die "OM 包 SHA256 校验失败，安装包可能损坏 (日志: $LOG_DIR/extract_${TIMESTAMP}.log)"
        log_info "OM 包 SHA256 校验通过"
    fi

    tar -xzf "$om_tarball" -C "$EXTRACT_DIR" >> "$LOG_DIR/extract_${TIMESTAMP}.log" 2>&1 \
        || die "OM 包解压失败 (日志: $LOG_DIR/extract_${TIMESTAMP}.log)"

    GS_PREINSTALL_BIN=$(find "$EXTRACT_DIR" -maxdepth 3 -name "gs_preinstall" -type f | head -n 1)
    [ -n "$GS_PREINSTALL_BIN" ] && [ -f "$GS_PREINSTALL_BIN" ] || die "未找到 gs_preinstall (解压目录: $EXTRACT_DIR)"
    chmod +x "$GS_PREINSTALL_BIN" 2>/dev/null || true
    # 解压产物归属数据库 OS 用户（gs_install 以 omm 读取安装包与响应文件）
    chown -R "$DB_OS_USER:$DB_OS_GROUP" "$EXTRACT_DIR"
    log_info "定位前置脚本: $GS_PREINSTALL_BIN"
}

#==================== gs_preinstall 前置（root） ====================
run_gs_preinstall() {
    log_info "执行 gs_preinstall 前置环境准备（root）"
    local script_dir; script_dir="$(dirname "$GS_PREINSTALL_BIN")"
    if ! (cd "$script_dir" && timeout "${CMD_TIMEOUT}" ./gs_preinstall \
            -U "$DB_OS_USER" -G "$DB_OS_GROUP" -X "$RESPONSE_XML" --non-interactive) \
            >> "$LOG_DIR/preinstall_${TIMESTAMP}.log" 2>&1; then
        log_error "gs_preinstall 失败，日志末尾:"
        tail -n 50 "$LOG_DIR/preinstall_${TIMESTAMP}.log" >&2 || true
        die "gs_preinstall 执行失败"
    fi
    log_info "gs_preinstall 完成"
}

#==================== gs_install 静默安装（omm 用户） ====================
run_gs_install() {
    log_info "执行 gs_install 静默安装（$DB_OS_USER 用户，安装结束自动启动集群）"
    if ! run_as_db_user gs_install -X "$RESPONSE_XML" \
            "--gsinit-parameter=--pwpasswd=${DB_PASS}" \
            "--gsinit-parameter=--locale=${GAUSS_LOCALE}" \
            >> "$LOG_DIR/install_${TIMESTAMP}.log" 2>&1; then
        log_error "gs_install 失败，日志末尾:"
        tail -n 50 "$LOG_DIR/install_${TIMESTAMP}.log" >&2 || true
        die "gs_install 执行失败"
    fi
    [ -d "$GAUSSDB_APP_PATH/bin" ] || die "安装后未找到 $GAUSSDB_APP_PATH/bin，安装可能未成功"
    log_info "gs_install 完成，集群已自动启动"
}

#==================== 集群状态 + SQL 验证 ====================
start_and_verify() {
    log_info "执行集群状态与 SQL 连通性验证"
    sleep 5
    local result
    if result=$(run_as_db_user gs_om -t status 2>&1); then
        echo "$result" >> "$LOG_DIR/verify_${TIMESTAMP}.log"
        if echo "$result" | grep -q "cluster_state.*Normal"; then
            log_info "集群状态验证通过 (cluster_state: Normal)"
        else
            log_warn "集群状态非 Normal，详见 $LOG_DIR/verify_${TIMESTAMP}.log"
        fi
    else
        log_warn "gs_om -t status 执行失败: $result"
    fi

    if result=$(run_as_db_user gsql -d postgres -p "$PORT_NUM" -c "SELECT 1;" 2>&1); then
        log_info "SQL 登录验证通过"
        echo "$result" | head -5 >> "$LOG_DIR/verify_${TIMESTAMP}.log"
    else
        die "gsql 登录验证失败: $result"
    fi
    unset DB_PASS DB_PASSWORD
}

#==================== 清理 ====================
cleanup() {
    unset DB_PASS DB_PASSWORD 2>/dev/null || true
    [ -n "$EXTRACT_DIR" ] && [ -d "$EXTRACT_DIR" ] && rm -rf "$EXTRACT_DIR"
}

#==================== 主流程 ====================
main() {
    parse_args "$@"
    load_env_conf
    preflight_check
    render_xml_template        # 模板渲染 cluster_config.xml
    extract_package            # 解压 all 包 + OM 包 + SHA256 校验
    run_gs_preinstall          # gs_preinstall -U omm -G dbgrp -X xml --non-interactive
    run_gs_install             # gs_install -X xml --gsinit-parameter=--pwpasswd=
    start_and_verify           # gs_om -t status + gsql 验证

    log_info "===================================="
    log_info "openGauss 数据库安装部署完成（服务注册见 guide）"
    log_info "安装根目录: $INSTALL_PATH"
    log_info "程序目录:   $GAUSSDB_APP_PATH"
    log_info "数据目录:   $DATA_PATH"
    log_info "集群名:     $INSTANCE_NAME"
    log_info "端口:       $PORT_NUM"
    log_info "管理员:     $DB_OS_USER（初始用户与 OS 用户同名，本地免密）"
    log_info "===================================="
}

trap cleanup EXIT
main "$@"
