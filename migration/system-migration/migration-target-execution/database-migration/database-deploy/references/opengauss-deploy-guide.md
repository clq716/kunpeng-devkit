# openGauss 企业版部署参考指南（7.x）

> 本文档是 openGauss 在鲲鹏 ARM (aarch64) 平台静默部署的完整参考，整合安装脚本、响应模板、清理脚本的使用说明。
> Agent 执行部署时应以本文件为准。
> **强制约束**：执行本指南前必须先读并遵守 [../database-deploy.md](../database-deploy.md) 的全局规则——目标数据库已存在检测与用户确认、失败后回滚与清理（cleanup 脚本调用须经确认）、默认密码明文展示、安装报告 JSON 字段与防火墙端口放行；本指南仅承载 openGauss 专属参数与步骤。

---

## 资产清单

| 文件 | 路径 | 用途 |
|------|------|------|
| `opengauss_silent_install.sh` | `database-migration/database-deploy/scripts/opengauss/` | 静默安装主脚本：解压 all/OM 包、SHA256 校验、渲染 cluster_config.xml、gs_preinstall 前置、gs_install 静默安装、gs_om/gsql 验证 |
| `opengauss_silent.xml` | `database-migration/database-deploy/assets/opengauss/` | 单节点集群配置模板（envsubst 渲染官方 cluster_config.xml 全部参数） |
| `opengauss_cleanup.sh` | `database-migration/database-deploy/scripts/opengauss/` | 卸载清理脚本：停服务、杀进程、官方卸载、删目录、删用户 |
| `opengauss-deploy-guide.md` | `database-migration/database-deploy/references/` | 本文档 |

> 卸载清理使用专属脚本 `database-migration/database-deploy/scripts/opengauss/opengauss_cleanup.sh`。

---

## 前置条件

| 项目 | 要求 |
|------|------|
| 架构 | aarch64（鲲鹏 920 / ARMv8） |
| OS | openEuler 24.03（glibc ≥ 2.38，使用 openEuler 24.03 构建）；openEuler 22.03（glibc 2.34，使用 openEuler 22.03 构建）；glibc ≥ 2.28 且 < 2.34 的目标机（如麒麟 V10）按下方「麒麟 V10 目标机部署路线」改用 openEuler 20.03 构建（麒麟 V10 需补装 readline 7 库） |
| 依赖命令 | `tar` `bzip2` `python3` `sha256sum` `envsubst`（gettext） |
| 必需运行库 | glibc / libaio / ncurses / readline / zlib；gs_preinstall 额外要求 unixODBC、openblas、java RPM（7.0.0 实测，缺包报 GAUSS-51405），部署前按「部署流程 1」预检预装 |
| 执行权限 | root 执行脚本（gs_preinstall 仅支持 root）；gs_install 与数据库进程由脚本自动 su 切换至 omm 用户 |
| 安装包 | openGauss 企业版 all 包（openEuler 24.03 目标机用 `openGauss-All-7.0.0-openEuler24.03-aarch64.tar.gz`；openEuler 22.03 目标机用 `openGauss-All-7.0.0-openEuler22.03-aarch64.tar.gz`；glibc ≥ 2.28 且 < 2.34 目标机（如麒麟 V10）用 `openGauss-All-7.0.0-openEuler20.03-aarch64.tar.gz`，内含 `openGauss-OM-*.tar.gz`；旧命名 `openGauss-<ver>-openEuler-64bit-all.tar.gz`（内含 `*-om.tar.gz`）均可识别） |
| 用户/组 | 脚本自动创建 `omm:dbgrp`（用户已存在时自动补齐 dbgrp 组成员关系） |
| License | 无需（openGauss 为开源数据库） |
| 防火墙 | 安装期间 firewalld 必须处于关闭状态（gs_preinstall 硬性要求），阶段3初验后再统一放行端口 |
| 资源 | 内存 ≥ 4GB，安装目录磁盘剩余 ≥ 10GB |

---

## 参数说明

### 环境配置文件 (install_env.conf)

阶段1生成，脚本通过 `--env-conf` 加载，关键字段：

| 变量 | 说明 | 默认值 |
|------|------|--------|
| `INSTALL_PATH` | 安装根目录（app/om/tmp/corefile 目录均派生于此） | `/opt/huawei` |
| `DATA_PATH` | 数据目录（dataNode1） | `$INSTALL_PATH/install/data/dn` |
| `INSTANCE_NAME` | 集群名（clusterName） | `dbCluster` |
| `DB_PASSWORD` | 初始用户 `omm` 的数据库密码 | `openGauss_123`（脚本未提供时从本文件表格兜底读取） |
| `PORT_NUM` | 监听端口（dataPortBase） | `15400` |
| `GAUSSDB_LOG_PATH` | 数据库运行日志目录（gaussdbLogPath） | `$INSTALL_PATH/log` |
| `GAUSS_LOCALE` | 初始化区域（决定数据库编码，`en_US.utf8` 即 UTF8） | `en_US.utf8` |
| `NODE_NAME` | 主机名（缺省自动取 `hostname`） | 自动探测 |
| `BACK_IP` | 本机后端 IP（缺省自动取 `hostname -I` 首地址） | 自动探测 |

### 命令行参数

| 参数 | 必选 | 说明 |
|------|:----:|------|
| `--env-conf=FILE` | 是 | 环境配置文件 |
| `--package=FILE` | 是 | openGauss 企业版 all 包路径 |
| `--xml-template=FILE` | 否 | cluster_config.xml 模板（默认自动定位 `assets/opengauss/opengauss_silent.xml`） |
| `--db-pass=PWD` | 否 | 初始用户密码（命令行优先于 env-conf 的 `DB_PASSWORD`；两者均未提供时从本文件上方表格的默认值兜底读取） |
| `--extract-dir=DIR` | 否 | 解压临时目录 |
| `--log-dir=DIR` | 否 | 日志目录 |

> `INSTALL_PATH`/`DATA_PATH`/`PORT_NUM` 等安装参数统一由 `--env-conf` 提供；`DB_PASSWORD` 可由 `--db-pass` 命令行覆盖，未提供时从本文件表格兜底读取默认值。密码使用完毕后脚本自动 `unset`。
> 密码复杂度：8-16 位，至少包含大写字母/小写字母/数字/特殊字符中的三类；特殊字符仅限 `~!@#%^&*()-_=+|[]{}:,<.>/?`，禁用引号、反斜杠与空格。
> 初始数据库用户与 OS 用户同名（`omm`），本地 `gsql` 免密登录，集群初始数据库为 `postgres`。

---

## 部署流程

### 1. 系统前置确认
- 确认 firewalld 已关闭（`systemctl is-active firewalld` 非 active）；脚本前置检查不通过会直接终止
- 预装 unixODBC、openblas：`yum install -y unixODBC openblas`（幂等，已装则跳过；不预装会在 gs_preinstall 阶段报 GAUSS-51405 缺包，导致"失败一次、补包重跑"）
- 预检 java RPM：gs_preinstall 的 SOFTWARE_LIST 含 java，按 `rpm -qa | grep java` 校验**已安装 RPM 名称**——仅 tarball JDK、或 `java -version` 可用均不算，必须 RPM 命中；系统已预装 java-11 等含 java 名称 RPM 时直接跳过（先检后装，不在已有 Java 环境重复安装）。该 RPM 仅用于满足 gs_preinstall 检查，不影响应用侧 tarball JDK（应用以显式 JAVA_HOME/路径运行）：

```bash
if rpm -qa | grep -q java; then
  echo "已存在 Java RPM，跳过安装"
else
  yum install -y java-1.8.0-openjdk-headless \
    || yum install -y java-11-openjdk-headless \
    || yum install -y java-17-openjdk-headless
fi
rpm -qa | grep -q java && echo "java 检查通过" || echo "仍未命中：请检查 OS 仓库，手工安装任一 openjdk RPM 后再继续"
```

  版本口径：gs_preinstall 只校验 RPM 名称、不校验版本（java-11 实测可过检）；默认 `java-1.8.0-openjdk-headless`（对齐官方依赖表建议版本 1.8，headless 即满足检查），仓库无 1.8 时逐级回退 11/17，补丁版本由 yum 解析；不与"应用 JDK 基线"挂钩（应用 JDK 由中间件路线以 tarball 独立部署）。
- 其余系统准备由脚本自动完成：创建 `omm:dbgrp`、补写 `/etc/hosts` 映射、配置 root 本机 ssh 免密（gs_preinstall pssh 依赖）、必需依赖库校验；sysctl/limits 等 OS 参数由 gs_preinstall 自动设置（无需 Agent 手工配置，也无 limits.conf 标记块）

### 2. 执行静默安装脚本
`opengauss_silent_install.sh` 脚本内分模块负责：
- 前置检查-> 解压 all/OM 包 -> 创建 cluster_config.xml -> gs_preinstall -> gs_install -> 启动验证
- 通过下文脚本调用示例执行。

### 3. systemd 服务注册（Agent 执行）

静默安装脚本完成后，Agent 按以下步骤收尾：

**环境变量**：无需处理，gs_preinstall 已自动写入 omm 用户 `~/.bashrc`（GPHOME/GAUSSHOME/GAUSSLOG 等）。

**systemd 服务**（root 创建 `/etc/systemd/system/opengaussd.service`）：
```ini
[Unit]
Description=openGauss Database Service
After=network.target

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/bin/su - omm -c "gs_om -t start"
ExecStop=/bin/su - omm -c "gs_om -t stop"
TimeoutStartSec=300
TimeoutStopSec=300

[Install]
WantedBy=multi-user.target
```
```bash
systemctl daemon-reload && systemctl enable opengaussd
# 服务接管前先停掉 gs_install 直接启动的集群
su - omm -c "gs_om -t stop"
systemctl start opengaussd
systemctl status opengaussd
```

---

## 调用示例

> 下例以 openEuler 22.03 构建文件名为例；实际 `--package` 取 migration-plan 中按目标机 OS 自动选定的构建包路径（openEuler 24.03 → 24.03 构建、openEuler 22.03 → 22.03 构建、麒麟 V10 等 → 20.03 构建），不得照抄示例文件名。

```bash
# 完整流水线模式（阶段1已生成 install_env.conf，以 root 执行）
#   密码：--db-pass 优先于 env-conf 的 DB_PASSWORD；两者均未提供时从本文件表格兜底读取
sh scripts/opengauss/opengauss_silent_install.sh \
  --env-conf=$WORK_DIR/build/install_env.conf \
  --package=$MIGRATION_WORK_DIR/packages/openGauss-All-7.0.0-openEuler22.03-aarch64.tar.gz \
  --log-dir=$WORK_DIR/logs \
  ${DB_PASSWORD:+"--db-pass=$DB_PASSWORD"}

# 显式指定模板
sh scripts/opengauss/opengauss_silent_install.sh \
  --env-conf=$WORK_DIR/build/install_env.conf \
  --package=$MIGRATION_WORK_DIR/packages/openGauss-All-7.0.0-openEuler22.03-aarch64.tar.gz \
  --xml-template=assets/opengauss/opengauss_silent.xml \
  --extract-dir=$WORK_DIR/tmp/opengauss \
  --log-dir=$WORK_DIR/logs \
  ${DB_PASSWORD:+"--db-pass=$DB_PASSWORD"}
```

---

## 卸载清理

### opengauss_cleanup.sh（openGauss 专用卸载）

执行流程：
1. 停止并卸载 `opengaussd` systemd 服务
2. 尽力以 omm 执行 `gs_om -t stop` 停止集群（超时兜底）
3. 杀死残留 `gaussdb` / `om_monitor` / `cm_agent` / `cm_server` 进程
4. 尽力执行官方 `gs_uninstall --delete-user`（OM 工具存在才执行，失败仅告警）
5. 删除安装目录、数据目录、日志目录
6. 删除 `omm` 用户和 `dbgrp` 组

```bash
sudo sh scripts/opengauss/opengauss_cleanup.sh
```

> sysctl/limits 等 OS 参数由 gs_preinstall 自动设置；如需彻底还原系统配置，请在删除 omm 用户前参考 openGauss 官方 `gs_postuninstall` 工具执行。

---

## 安装日志产物

| 日志文件 | 内容 |
|----------|------|
| `extract_<ts>.log` | all/OM 包解压与 SHA256 校验输出 |
| `preinstall_<ts>.log` | gs_preinstall 前置输出 |
| `install_<ts>.log` | gs_install 静默安装输出 |
| `verify_<ts>.log` | gs_om 状态与 gsql 验证输出 |

---

## 麒麟 V10（glibc 2.28）目标机部署路线

麒麟 V10 无 openGauss 官方专属企业版包（官方仅提供 openEuler 20.03/22.03/24.03 的 AArch64 构建），且其 glibc 2.28 与 openEuler 22.03 构建（glibc ≥ 2.34）不兼容（实测 gs_preinstall/gs_install/gs_om 捆绑的 Python 生态库逐个加载失败）。正确路线（已在麒麟 V10 实测验证故障根因）：

**第 1 步：补装 readline 7 库**（openEuler 20.03 构建的 gsql 链接 `libreadline.so.7`，麒麟 V10 只自带 readline 8；两者 soname 不同、共存无冲突，不改动系统 readline 8。命令已内置存在性检测：系统已注册 readline 7 时自动跳过下载与安装（如 openEuler 20.03、统信 UOS），可安全重复执行；补装前后校验 readline 8 文件 md5 指纹，确保其零改动。RPM 同时提供伴生 `libhistory.so.7`，一并提取以防其它交互工具需要）：

```bash
if ldconfig -p | grep -q 'libreadline\.so\.7'; then
  echo "readline 7 已存在，跳过补装"
else
  md5sum /usr/lib64/libreadline.so.8* > rl8.md5 2>/dev/null   # 补装前记录 readline 8 指纹
  wget https://repo.openeuler.org/openEuler-20.03-LTS/everything/aarch64/Packages/readline-7.0-13.oe1.aarch64.rpm
  rpm2cpio readline-7.0-13.oe1.aarch64.rpm | cpio -idmv './usr/lib64/libreadline.so.7*' './usr/lib64/libhistory.so.7*'
  sudo cp usr/lib64/libreadline.so.7* usr/lib64/libhistory.so.7* /usr/lib64/
  sudo ldconfig
  [ -s rl8.md5 ] && md5sum -c rl8.md5 && echo "readline 8 指纹校验通过，原样未动" && rm -f rl8.md5
fi
ldconfig -p | grep 'libreadline\.so\.7'   # 终验：应输出 libreadline.so.7 的注册记录
ldconfig -p | grep 'libreadline\.so\.8' || echo "本机无 readline 8（无影响对象）"   # 终验：readline 8 注册原样保留
```

**第 2 步：安装包改用 openEuler 20.03 构建**（glibc 2.28 与麒麟 V10 精确匹配，OM 工具链可正常运行）：

```
https://opengauss.obs.cn-south-1.myhuaweicloud.com/7.0.0/openEuler20.03/arm/openGauss-All-7.0.0-openEuler20.03-aarch64.tar.gz
```

**第 3 步**：按正常流程执行安装脚本，`--package` 指向上述 20.03 构建 all 包。

> 备选：6.0.6 的 20.03 构建（`https://opengauss.obs.cn-south-1.myhuaweicloud.com/6.0.6/openEuler20.03/arm/openGauss-All-6.0.6-openEuler20.03-aarch64.tar.gz`，6.x 系列最终补丁版，维护至 2027/09）同样适用本路线。glibc 属系统级组件，禁止为装库而升级/降级系统 glibc。

---

## 常见问题

| 问题 | 原因 | 解决 |
|------|------|------|
| gs_preinstall 报防火墙相关错误 | firewalld 运行中 | 安装期间 `systemctl stop firewalld`，初验后重新启用 firewalld 并放行 `PORT_NUM` 端口 |
| GAUSS-51248 hostname 不一致 | `/etc/hostname` 含多余内容或与实际主机名不符 | 清理 `/etc/hostname` 与 `/etc/hosts` 后重试 |
| gs_preinstall 报 OS 版本不支持 | 麒麟 V10 使用了 openEuler 包 | 7.0.0 企业版官方仅提供 openEuler 20.03/22.03/24.03（AArch64）构建，无麒麟专属包；麒麟 V10 按「麒麟 V10 目标机部署路线」选 20.03 构建 + 补装 readline 7 库 |
| openEuler 24.03 目标机安装 22.03 构建被版本保护拒绝 | OM 安装器按内置 OS 支持列表硬性校验版本，构建与目标 OS 代际不匹配即拒绝，glibc 向后兼容不能绕过（实测） | 目标机 openEuler 24.03 必须改用 24.03 构建，openEuler 22.03 用 22.03 构建；构建选择按路线表 OS 匹配，不得以 glibc 兼容替代 |
| gs_preinstall/gs_install/gs_om 的 Python 生态库逐个加载失败 | 使用了 openEuler 22.03 构建（要求 glibc ≥ 2.34），麒麟 V10 为 glibc 2.28 | 换用 openEuler 20.03 构建（glibc 2.28 匹配，见「麒麟 V10 目标机部署路线」）；禁止为装库升级系统 glibc |
| gs_install 首次失败报 "Failed to encrypt the password for database" | openEuler 20.03 构建的 gsql 链接 `libreadline.so.7`，麒麟 V10 仅自带 readline 8（`libreadline.so.8`），密码加密组件加载失败 | 按「麒麟 V10 目标机部署路线」第 1 步补装 readline 7 库（rpm2cpio 提取 `libreadline.so.7*` 与伴生 `libhistory.so.7*` 至 /usr/lib64 后 ldconfig，与 readline 8 共存无冲突） |
| 内存不足报错 | 低于官方最低要求 | 内存扩容至 4GB 以上 |
| 缺少 libaio/libreadline | 运行库未安装 | `yum install -y libaio readline` |
| gs_preinstall 报 GAUSS-51405 缺包（如 unixODBC、openblas、java） | openGauss 7.0.0 OM 依赖清单比脚本预检的 5 库更宽，不同 OS 缺的包可能不同；java 按 RPM 名称检查，仅 tarball JDK 或 `java -version` 可用不算 | 按报错给出的包名 `yum install -y <包名>` 后重跑脚本（快速失败、无半装状态，重跑安全）；java 按「部署流程 1」先检后装（已有含 java 名称 RPM 即跳过，未命中默认装 java-1.8.0-openjdk-headless 并逐级回退 11/17）；部署前预检预装可避免本次失败 |
| gs_install 密码报错 | 密码复杂度不足或含禁用字符 | 使用 8-16 位、三类以上字符，避开引号/反斜杠/空格 |
| gs_install 不识别 --pwpasswd | 个别版本工具差异 | 查看日志确认 gs_install 版本，必要时交互式安装或更换包版本 |
| 端口 15400 被占用 | 冲突 | env-conf 中修改 `PORT_NUM` |
| /etc/hosts 缺映射 | 脚本自动追加失败 | 手工追加 `BACK_IP NODE_NAME` 后重试 |
| python3 缺失 | 依赖未安装 | `yum install -y python3` |
| gsql 登录失败 | 集群未启动或端口不符 | `su - omm -c "gs_om -t status"` 检查集群状态与 `PORT_NUM` |
| gs_om 命令找不到 | omm 环境变量未加载 | 使用 `su - omm` 登录后执行，勿用 `su omm` |

---
