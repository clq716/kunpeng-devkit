#!/bin/bash
# openGauss 卸载清理脚本（对应安装脚本 scripts/opengauss/opengauss_silent_install.sh）
# 详见 references/opengauss-deploy-guide.md
set -euo pipefail
log_info(){ echo "[$(date '+%F %T')] INFO $*"; }
log_warn(){ echo "[$(date '+%F %T')] WARN $*" >&2; }

INSTALL_PATH="${INSTALL_PATH:-/opt/huawei}"
DATA_PATH="${DATA_PATH:-$INSTALL_PATH/install/data/dn}"
GAUSSDB_LOG_PATH="${GAUSSDB_LOG_PATH:-$INSTALL_PATH/log}"
OM_SCRIPT="$INSTALL_PATH/install/om/script"

# 停止 opengaussd systemd 服务（服务由 Agent 按 guide 注册）
if systemctl list-unit-files 2>/dev/null | grep -q "^opengaussd\.service"; then
    log_info "停止并卸载系统服务 opengaussd"
    systemctl disable --now opengaussd 2>/dev/null || true
    rm -f /usr/lib/systemd/system/opengaussd.service /etc/systemd/system/opengaussd.service \
          /etc/systemd/system/multi-user.target.wants/opengaussd.service
    systemctl daemon-reload
    systemctl reset-failed opengaussd 2>/dev/null || true
fi

# 尽力以 omm 停止集群（OM 工具与 omm 用户存在时；超时兜底避免卸载脚本挂起）
if id omm >/dev/null 2>&1 && [ -f "$OM_SCRIPT/gs_om" ]; then
    log_info "尝试以 omm 停止 openGauss 集群"
    timeout 120 su - omm -s /bin/bash -c "'$OM_SCRIPT/gs_om' -t stop" >/dev/null 2>&1 \
        || log_warn "gs_om -t stop 失败，继续强制清理"
fi

# 停止残留进程（gaussdb 数据库进程 + om_monitor/cm_agent/cm_server 运维进程）
# 注意：grep 无匹配返回非零，pipefail 下需 || true 兜底
PIDS=$(ps -ef | grep -E 'gaussdb|om_monitor|cm_agent|cm_server' | grep -v grep | awk '{print $2}' || true)
if [ -n "${PIDS}" ]; then
    log_info "杀死残留进程: ${PIDS}"
    kill ${PIDS} 2>/dev/null || true
    sleep 2
    kill -9 ${PIDS} 2>/dev/null || true
fi

# 尽力执行官方卸载（gs_uninstall 存在才执行，超时兜底，失败仅告警）
if id omm >/dev/null 2>&1 && [ -f "$OM_SCRIPT/gs_uninstall" ]; then
    log_info "尝试执行官方 gs_uninstall 卸载"
    timeout 300 su - omm -s /bin/bash -c "'$OM_SCRIPT/gs_uninstall' --delete-user" >/dev/null 2>&1 \
        || log_warn "官方 gs_uninstall 执行失败，继续强制清理"
fi

# 清理目录
log_info "删除安装目录: ${INSTALL_PATH}"
rm -rf "${INSTALL_PATH}"
log_info "删除数据目录: ${DATA_PATH}"
rm -rf "${DATA_PATH}"
log_info "删除日志目录: ${GAUSSDB_LOG_PATH}"
rm -rf "${GAUSSDB_LOG_PATH}"

# 删除用户组
userdel -r omm 2>/dev/null || log_warn "omm 用户删除失败（可能仍有进程占用或已删除）"
groupdel dbgrp 2>/dev/null || log_warn "dbgrp 组删除失败（可能非空或已删除）"
log_info "openGauss 卸载清理完成"
