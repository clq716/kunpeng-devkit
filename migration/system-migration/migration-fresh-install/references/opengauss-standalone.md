# openGauss 企业版单机部署

本指南适用于选定 openGauss 企业版单机部署的任务。示例以鲲鹏平台的 7.0.0 完整介质为基准。其他版本按实际介质的目录、依赖清单和命令帮助核对。命令中的 `FRESH_INSTALL_CLI` 指 `scripts/fresh_install.py` 的实际绝对路径。

- [阶段 3 计划、确认与预检](#阶段-3-计划确认与预检)
- [阶段 4 执行与组件验收](#阶段-4-执行与组件验收)
  - [业务库兼容模式](#业务库兼容模式)
  - [修复与恢复](#修复与恢复)
- [阶段 5 结果交付](#阶段-5-结果交付)

## 阶段 3 计划、确认与预检

### 选包与一次性预检

先读取目标机架构、发行版和运行库版本。

```bash
uname -m
cat /etc/os-release
getconf GNU_LIBC_VERSION
```

按发行版和版本选择介质，再核对实际运行库。部署材料按 openEuler 24.03 的 `glibc` 2.38、22.03 的 2.34 和 20.03 的 2.28 核对 ABI。跨发行版选包时，确认所选 OM 支持目标发行版。下载地址来自部署材料，按任务确认的版本和平台选择。

| 目标平台 | 介质构建 | 7.0.0 鲲鹏企业版示例 |
| --- | --- | --- |
| openEuler 24.03 LTS | openEuler 24.03 | `https://opengauss.obs.cn-south-1.myhuaweicloud.com/7.0.0/openEuler24.03/arm/openGauss-All-7.0.0-openEuler24.03-aarch64.tar.gz` |
| openEuler 22.03 LTS | openEuler 22.03 | `https://opengauss.obs.cn-south-1.myhuaweicloud.com/7.0.0/openEuler22.03/arm/openGauss-All-7.0.0-openEuler22.03-aarch64.tar.gz` |
| openEuler 20.03 LTS | openEuler 20.03 | `https://opengauss.obs.cn-south-1.myhuaweicloud.com/7.0.0/openEuler20.03/arm/openGauss-All-7.0.0-openEuler20.03-aarch64.tar.gz` |
| 麒麟 V10 等跨发行版环境 | 材料中的 20.03 构建为待核实候选 | 核对目标版本、OM 支持条件和 readline 7 依赖，再按确认的来源获取介质 |

若用户选择 6.0.6，部署材料提供的 20.03 构建示例为 `https://opengauss.obs.cn-south-1.myhuaweicloud.com/6.0.6/openEuler20.03/arm/openGauss-All-6.0.6-openEuler20.03-aarch64.tar.gz`。将拟用完整版本、平台构建和来源写入分析结果，由用户确认。发行版或版本无法明确匹配时，请用户提供适配介质或确认候选。可从官方软件包清单核对构建与介质名称。 [openGauss 软件包](https://opengauss.org/en/download/)

在 `gs_preinstall` 前一次完成下列核对。可先做只读探测，再把缺项写入同一份计划。

| 检查项 | 处理 |
| --- | --- |
| 主机、空间、权限 | 核对鲲鹏 Linux 环境、`root` 预安装权限、安装账户和组。资料给出的起点为 4 GB 内存和 10 GB 安装空间，另计解包和业务数据需求。按介质核对工具版本及可用空间。 |
| 实例、端口、目录 | 核对安装所需端口、软件及数据目录和已注册服务。为实例选择独立的短 socket 目录，按“单节点配置”在预安装前核对完整路径长度和目录权限。发现已有实例或残留时保留现场，记录实际占用，由用户决定保留、换位置或专项处理。 |
| 程序目录的位置 | 从实际 XML 读取 `gaussdbAppPath`。首次安装仅准备父目录，由 OM 创建程序目录的版本链接。检查该路径尚未存在，并核对父目录为空或安装账户可写、可进入。 |
| RPM 前置依赖 | 按选定 OM 介质的依赖清单查询已安装包。附件列出的重点是 `unixODBC`、`openblas` 和 Java RPM。若该构建按 RPM 名称检查 Java，先核对已装的 Java RPM，再从目标仓库选定缺失的包。应用侧 tarball JDK 单独核对。 |
| 运行库和 ABI | 核对该构建实际需要的 glibc、libaio、ncurses、readline 和 zlib。20.03 候选重点检查 `libreadline.so.7`、伴随的 `libhistory.so.7` 以及 ncurses/tinfo 符号。缺少 readline 7 时，在预安装前按“20.03 构建的 readline 7 兼容介质”准备 Server 工作副本。 |
| 初始数据库密码 | 调用 `gs_preinstall` 前，按“初始密码”和命令示例校验 `OPENGAUSS_ADMIN_PASSWORD`。 |
| 主机名与 locale | 核对 `hostname`、`getent hosts` 的实际解析和选用 IP。多网卡时按实际通信网络选择 IP。用 `locale -a` 确认拟用 locale，初始化前确认编码。 |
| OM 互信与 OS 参数 | 核对选用介质的非交互 SSH 要求和实际账户目录权限。按该介质的帮助运行只读 `gs_checkos` 诊断（如 `-i A`，配合同一份 XML 和目标节点），在 `gs_preinstall` 前处理阻塞项。拟修改的 OS 参数逐项写入计划，核对作用范围和原值。 |

1. 用 `rpm -q unixODBC openblas` 核对附件列出的依赖，用 `rpm -qa` 按所选 OM 的检测规则核对已安装的 Java RPM。缺项用 `package_install` 补齐。附件列出的 headless Java 候选为 8、11、17，按目标仓库及 OM 实际条件选定一种。应用 JDK 独立选型。
2. 用 `getent passwd`、`getent group` 和 `id -nG` 核对实际安装账户、组、家目录和组成员关系。新装且缺失时，把建立组、创建可登录且有家目录的数据库 OS 用户写入准备步骤。预安装前由该账户验证家目录、介质、XML、日志和临时目录的实际可访问性。对于要求本机 SSH 的介质，验证计划指定账户能完成实际节点的非交互连接。
3. 所选构建依赖 readline 7 时，先用 `ldconfig -p` 检查实际运行库。缺少时优先使用与构建和目标 ABI 匹配的预编译介质。资料中提供了 openEuler 20.03 鲲鹏环境的 `readline-7.0-13.oe1.aarch64.rpm`。 [附件中的 RPM 来源](https://repo.openeuler.org/openEuler-20.03-LTS/everything/aarch64/Packages/readline-7.0-13.oe1.aarch64.rpm)
4. 需要补库时用计划的 `download` 获取选定介质，或导入本地包。在数据库组件内准备空目录 `$OG_ROOT/compat/readline7/`，检查 RPM 文件清单，用 `rpm2cpio` 和 `cpio` 一并提取 `libreadline.so.7*`、`libhistory.so.7*`，保留链接及其目标文件。将实际库目录记为 `$OG_READLINE_LIB_DIR`，用于制作 Server 工作副本。

对附件列出的 RPM，可将以下命令写入准备步骤。将 `$OG_READLINE_RPM` 设为任务内 RPM 的实际绝对路径，按已核对的成员路径提取。

```bash
(
  set -euo pipefail
  cd -- "$OG_ROOT/compat/readline7"
  rpm2cpio "$OG_READLINE_RPM" | cpio -idm \
    './usr/lib64/libreadline.so.7*' './usr/lib64/libhistory.so.7*'
)
```

安装前从 Server 包检查 `gs_guc`、`gaussdb`、`gsql` 的运行库，使用实际构建的 `lib/` 模拟安装后的加载路径。以 `ldd -r` 核对缺失库和未解析符号，重点确认 readline 7 所需的 ncurses/tinfo 和 `UP` 符号。

### 任务目录与计划步骤

将存放 OM 介质、XML 和过程日志的组件工作目录记为 `$OG_ROOT`，对应 `${component}`。按 `references/plan-fields.md` 声明实际部署目录，并在 XML 中填入实际路径。`tmpMppdbPath` 使用实例专用短目录。预安装需要 `root` 时，在组件中声明 `requires_root`。

| 计划步骤 | 操作和检查点 |
| --- | --- |
| `acquire-media` | 使用已导入的本地介质，或用 `download` 以稳定制品 ID 下载选定的 all 包。预算最多三次，缺失时请用户补包。 |
| `prepare-dependencies` | 完成前置检查、有限的系统包安装及所需的兼容库准备。保存实际缺项、补齐结果和安装账户可见的运行环境。 |
| `prepare-account` | 核实或准备数据库 OS 用户、组、家目录及登录环境。 |
| `prepare-media` | 解包 all 与 OM。将本次选定的 `openGauss-Server-*.tar.bz2` 和同构建的 `.sha256` 一并复制到 OM 解包根目录，与 `script/` 同级。需补 readline 7 时，先生成兼容 Server 包和对应摘要，再将这一对文件放到 OM 根目录。验证 `./version.cfg` 可解包。 |
| `prepare-instance` | 用 `write` 生成单节点 XML，核对安装账户对 `gaussdbAppPath` 父目录的写入和进入权限，以及端口和完整 socket 路径。只准备 `installer-logs`、介质、配置及报告等计划自用目录和 `tmpMppdbPath` 实例专用短目录，按实际安装账户设置所属用户、组和权限。首次预安装前勿预建 `app`（即便是空目录）以及 XML 指定的 `logs`、`om`（`gaussdbToolPath`）、`core`、`data`（`dataNode1` 所在目录）。这些集群路径由 OM 的 `createDirs` 准备。 |
| `preinstall` | 校验 `OPENGAUSS_ADMIN_PASSWORD` 后，在实际 OM 脚本目录以 root 运行 `gs_preinstall`。保存原始日志，命令成功后生成 `preinstall.ok`。 |
| `install` | 切换到指定的数据库 OS 用户，校验其环境中的 `OG_INSTALL_PASSWORD` 后运行 `gs_install`。保存原始日志，命令成功后生成 `install.ok`。 |
| `prepare-business-db` | 创建或核对实际业务库。涉及数据库切换且目标支持相应模式时，按“业务库兼容模式”设置并查询生效值；不支持时跳过兼容模式设置。 |
| `verify` | 核对集群、端口、实际版本和 SQL。需要服务接管时，再验证服务启停和接管后的 SQL。 |

OM 在预安装的 `Creating cluster's path` 步骤中创建 `app → app_<hash>` 版本链接并指向 `$GAUSSHOME`。发现误建的真实 `app` 目录时，按“修复与恢复”中的 `GAUSS-50200` 核对归属并清理，再运行预安装。

介质要求 SSH 时，用实际安装账户创建自己的 `.ssh`。由管理员准备时，指定该账户与组为所有者，并以该账户验证目录可进入、可写及非交互连接。仅处理本实例所需的路径，沿用已有账号和密钥策略。

7.x 介质通常包含 `openGauss-OM-*.tar.gz`。部署材料也记录了 `*-om.tar.gz` 命名。按实际清单定位同一版本和构建的 OM、Server 及配套文件。为相关步骤明确声明 `provides_files`、`required_files`、`provides_commands` 和 `requires_commands`。

### OM 与 Server 介质就位

解包示例使用当前计划选定的绝对路径。用 `inspect` 查看 all 和 OM 归档的实际成员，分别解到任务内的空目录。

```bash
python3 "$FRESH_INSTALL_CLI" inspect "$OG_ALL_ARCHIVE" \
  --unpack-to "$OG_ROOT/media/all" --out "$OG_ROOT/reports/all-archive.json"
python3 "$FRESH_INSTALL_CLI" inspect "$OG_OM_ARCHIVE" \
  --unpack-to "$OG_ROOT/media/installer" --out "$OG_ROOT/reports/om-archive.json"
```

将实际包含 `script/gs_preinstall`、`script/gs_install` 的目录记为 `$OG_OM_ROOT`。`gs_preinstall` 从脚本位置回到 `script/..` 查找 Server 归档并提取 `./version.cfg`。在该目录准备选定构建的 Server 包和摘要，保留两者的实际文件名。将两项的绝对路径分别写入 `OG_MEDIA_SERVER` 和 `OG_MEDIA_SHA256`。使用兼容介质时，两项都指向下文生成的工作副本。

```bash
(
  set -eu
  shopt -s nullglob
  test -f "$OG_OM_ROOT/script/gs_preinstall"
  test -f "$OG_OM_ROOT/script/gs_install"
  test -s "$OG_MEDIA_SHA256"
  install -m 0644 -- "$OG_MEDIA_SERVER" "$OG_MEDIA_SHA256" "$OG_OM_ROOT/"
  server_name="$(basename -- "$OG_MEDIA_SERVER")"
  server_packages=("$OG_OM_ROOT"/openGauss-Server-*.tar.bz2)
  if (("${#server_packages[@]}" != 1)) ||
    [[ "${server_packages[0]}" != "$OG_OM_ROOT/$server_name" ]]; then
    printf '%s\n' 'OM root must contain exactly the selected Server archive' >&2
    exit 1
  fi
  tar -xOf "$OG_OM_ROOT/$server_name" ./version.cfg >/dev/null
)
```

把 OM 根目录下的实际 Server 包和摘要文件作为 `prepare-media` 的稳定产出，供 `preinstall` 和 `install` 声明文件依赖。核对安装账户可进入介质目录，并可读取这两项。

### 20.03 构建的 readline 7 兼容介质

麒麟 V10 只提供 `libreadline.so.8` 时，7.0.0 的 openEuler 20.03 构建仍需要 `libreadline.so.7`。`gs_preinstall` 写入的登录环境将 `LD_LIBRARY_PATH` 设为 `$GAUSSHOME/lib`。`gs_install` 在同一次调用内解包并初始化实例，内部加载 `~/.bashrc` 后启动 `gs_guc`，这会覆盖外部传入的 compat 路径。应在预安装前将匹配 ABI 的 `libreadline.so.7*` 和 `libhistory.so.7*` 放入 Server 包的 `lib/`，使安装解包后两组库直接落入 `$GAUSSHOME/lib`。

以 `$OG_SERVER_ARCHIVE`、`$OG_SERVER_SHA256` 表示原厂 Server 归档和摘要文件。下例按该介质的单行摘要格式生成兼容副本，输出位于 `$OG_ROOT/media/server-compatible/`。保留原厂归档和摘要，兼容副本沿用原包的文件名与顶层 `./version.cfg`、`./bin/`、`./lib/` 布局。将生成的归档和与之配对的新摘要用于上面的介质就位步骤。

```bash
(
  set -euo pipefail
  stage="$(mktemp -d "$OG_ROOT/media/readline-server.XXXXXX")"
  trap 'rm -rf -- "$stage"' EXIT
  tree="$stage/server"
  python3 "$FRESH_INSTALL_CLI" inspect "$OG_SERVER_ARCHIVE" \
    --unpack-to "$tree" --out "$OG_ROOT/reports/server-archive.json"
  test -s "$tree/version.cfg"
  test -x "$tree/bin/gs_guc"
  test -d "$tree/lib"
  shopt -s failglob
  cp -a -- "$OG_READLINE_LIB_DIR"/libreadline.so.7* \
    "$OG_READLINE_LIB_DIR"/libhistory.so.7* "$tree/lib/"
  for library in libreadline.so.7 libhistory.so.7; do
    if [[ ! -f "$tree/lib/$library" || "$(readlink -f -- "$tree/lib/$library")" != "$tree/lib/"* ]]; then
      printf 'Server lib/ needs a usable %s and its target\n' "$library" >&2
      exit 1
    fi
  done
  probe_log="$OG_ROOT/reports/gs-guc-libraries.log"
  if ! LC_ALL=C LD_LIBRARY_PATH="$tree/lib" ldd -r "$tree/bin/gs_guc" >"$probe_log" 2>&1 ||
    grep -Eq 'not found|undefined symbol' "$probe_log"; then
    printf 'gs_guc library validation failed. See %s\n' "$probe_log" >&2
    exit 1
  fi
  server_name="$(basename -- "$OG_SERVER_ARCHIVE")"
  sha_name="$(basename -- "$OG_SERVER_SHA256")"
  tar -cjf "$stage/$server_name" -C "$tree" .
  sha256sum -- "$stage/$server_name" | awk '{print $1}' > "$stage/$sha_name"
  destination="$OG_ROOT/media/server-compatible"
  mkdir -p -- "$destination"
  mv -- "$stage/$server_name" "$stage/$sha_name" "$destination/"
)
```

### 单节点配置

以下 XML 是部署材料中的单节点模板。将 `NODE_HOST`、`NODE_IP`、集群名和示例端口 `15400` 替换为计划值。`${component}` 解析为组件工作目录的绝对路径。将生成的 XML 保存为 `$OG_ROOT/config/cluster_config.xml`。示例采用无 CM 的单数据节点，字段以所选介质支持范围为准。

模板将 `tmpMppdbPath` 指向 `/tmp/og_dbCluster_15400`，对应示例集群和端口。按实例选用独立短目录，例如 `/tmp/og_<clusterName>_<port>` 或 `/tmp/og_<short-task-id>`。该目录必须位于组件及任务工作区外，使用绝对路径，并且实际数据库 OS 用户（示例为 `omm`）可写、可进入。

在 `gs_preinstall` 前，将生成后的 XML 中的 `tmpMppdbPath` 和 `dataPortBase` 分别填入 `OG_SOCKET_DIR` 和 `OG_PORT`，执行长度检查。完整路径 `<tmpMppdbPath>/.s.PGSQL.<port>` 必须 **≤107 字节**，包含目录、分隔符和 socket 文件名。超限时该步骤返回非零并终止，换用更短目录后重新校验。

```bash
OG_SOCKET_DIR=/tmp/og_dbCluster_15400
OG_PORT=15400
python3 - "$OG_SOCKET_DIR" "$OG_PORT" <<'PY' || exit 1
import os
import sys

directory, port = sys.argv[1:]
if not os.path.isabs(directory) or not port.isdecimal() or not 1 <= int(port) <= 65535:
    raise SystemExit("Use an absolute socket directory and a valid instance port")
path = os.path.join(directory, ".s.PGSQL." + port)
length = len(os.fsencode(path))
if length > 107:
    raise SystemExit("openGauss socket path is too long: {} bytes, {}".format(length, path))
print("openGauss socket path: {} bytes, {}".format(length, path))
PY
```

长度检查通过后，按计划准备实例专用目录。发现同名目录时先核对归属和占用。以实际数据库 OS 用户运行 `test -d`、`test -w` 和 `test -x`，任一失败时停止预安装。安装或重建后检查 `unix_socket_directory`。安装、服务和本地 socket 验收使用的 `PGHOST` 须与 XML 中的短路径一致。TCP 验收显式指定实际主机和端口。

```xml
<?xml version="1.0" encoding="UTF-8"?>
<ROOT>
  <CLUSTER>
    <PARAM name="clusterName" value="dbCluster"/>
    <PARAM name="nodeNames" value="NODE_HOST"/>
    <PARAM name="gaussdbAppPath" value="${component}/app"/>
    <PARAM name="gaussdbLogPath" value="${component}/logs"/>
    <PARAM name="tmpMppdbPath" value="/tmp/og_dbCluster_15400"/>
    <PARAM name="gaussdbToolPath" value="${component}/om"/>
    <PARAM name="corePath" value="${component}/core"/>
    <PARAM name="backIp1s" value="NODE_IP"/>
  </CLUSTER>
  <DEVICELIST>
    <DEVICE sn="NODE_HOST">
      <PARAM name="name" value="NODE_HOST"/>
      <PARAM name="azName" value="AZ1"/>
      <PARAM name="azPriority" value="1"/>
      <PARAM name="backIp1" value="NODE_IP"/>
      <PARAM name="sshIp1" value="NODE_IP"/>
      <PARAM name="dataNum" value="1"/>
      <PARAM name="dataPortBase" value="15400"/>
      <PARAM name="dataNode1" value="${component}/data/dn"/>
      <PARAM name="dataNode1_syncNum" value="0"/>
    </DEVICE>
  </DEVICELIST>
</ROOT>
```

将实际 XML 中 `gaussdbAppPath` 的绝对路径记为 `$OG_APP_PATH`。首装时只创建实例专用父目录，保留 `$OG_APP_PATH` 供 OM 创建链接。下面的检查用于首次预安装。恢复时若路径已经生成，须核对该链接指向当前实例与构建。

```bash
(
  set -eu
  app_parent="$(dirname -- "$OG_APP_PATH")"
  if [[ -e "$OG_APP_PATH" || -L "$OG_APP_PATH" ]]; then
    printf 'GAUSS-50200 precheck: initial app path already exists: %s\n' "$OG_APP_PATH" >&2
    exit 1
  fi
  test -d "$app_parent"
  first_entry="$(find "$app_parent" -mindepth 1 -maxdepth 1 -print -quit)"
  if [[ -n "$first_entry" ]] &&
    ! runuser -u "$OG_OS_USER" -- /bin/bash -c '[[ -w "$1" && -x "$1" ]]' check-app-parent "$app_parent"; then
    printf 'GAUSS-50202 precheck: %s must be empty or writable and searchable by %s\n' \
      "$app_parent" "$OG_OS_USER" >&2
    exit 1
  fi
)
```

## 阶段 4 执行与组件验收

### 预安装与安装

按已确认的计划执行安装。先核对实际工具的帮助和登录环境。`$OG_GS_PREINSTALL` 和 `$OG_GS_INSTALL` 是对应介质的绝对命令路径。两个步骤使用同一份 `$OG_XML`。安装步骤的 `$OG_SOCKET_DIR` 使用与 XML 中 `tmpMppdbPath` 一致的已校验目录。安装用户和组按计划指定，部署材料使用 `omm` 和 `dbgrp`。

#### 日志和步骤产出

OM 的 `GaussLog.__openLogFile` 将预安装和安装日志分别命名为 `preinstall-<YYYY-MM-DD_HHMMSS>.log` 和 `install-<YYYY-MM-DD_HHMMSS>.log`。即使 `-l` 指定固定名称，OM 仍会加时间戳。直接声明该固定名称会导致执行器报 `STEP_OUTPUT_MISSING`。

下方示例使用成功标记。准备步骤创建任务内的日志目录，并核对相应执行账户的写权限。每个安装步骤在同一条计划动作中运行 OM 并生成标记。计划按下表声明，原始日志仍以实际名称保留。

| 步骤 | `provides_files` | 前置标记的 `required_files` |
| --- | --- | --- |
| `preinstall` | `["${component}/preinstall.ok"]` | — |
| `install` | `["${component}/install.ok"]` | `["${component}/preinstall.ok"]` |

下游需要读取稳定名称的日志时，按 `references/plan-fields.md` 的“文件与目录产出”处理。每次 OM 调用使用独立日志目录，以定位本次生成的日志。

#### 初始密码

openGauss 7.0.0 初始密码长度为 8 至 15 位。手工输入和自动生成均使用 ASCII 大写字母、小写字母、数字及 `+`，四类各至少出现一次。自动生成时随机取 12 至 15 位，写入任务内权限为 `0600` 的凭据文件。 [gs_guc 加密参数](https://docs.opengauss.org/zh/docs/7.0.0/tool_and_commandreference/gs_guc.html)

以下命令用于创建新凭据文件，`$OG_ENV_FILE` 为任务内待创建的绝对路径。已有凭据文件时，按相同规则更新 `OPENGAUSS_ADMIN_PASSWORD` 并保留其他键。

```bash
python3 - "$OG_ENV_FILE" <<'PY'
import os
import secrets
import string
import sys

groups = (string.ascii_uppercase, string.ascii_lowercase, string.digits, "+")
alphabet = "".join(groups)
length = 12 + secrets.randbelow(4)
while True:
    password = "".join(secrets.choice(alphabet) for _ in range(length))
    if all(any(char in group for char in password) for group in groups):
        break
fd = os.open(sys.argv[1], os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
with os.fdopen(fd, "w", encoding="ascii") as credentials:
    credentials.write("OPENGAUSS_ADMIN_PASSWORD=" + password + "\n")
PY
```

#### 预安装

在 OM 介质的脚本所在目录运行，具体 `cwd` 使用绝对路径。非交互模式以所选版本支持和已具备的主机解析、互信条件为前提。把 OM 所需账户、SSH、sysctl 和 limits 调整写入计划。需要临时变更时，写明结束、失败和中断后的恢复动作。 [gs_preinstall 参数](https://docs.opengauss.org/zh/docs/7.0.0/tool_and_commandreference/gs_preinstall.html)

常规新装由 `root` 按“两个步骤的命令示例”运行 `gs_preinstall`，调用时省略 `--skip-os-set`。OM 的 `setAndCheckOSParameter` 先用 `gs_checkos -i B` 设置 OS 参数（SET），再用 `gs_checkos -i A` 检查（CHECK）。`--skip-os-set` 仅跳过 SET，CHECK 仍会运行，发现 `Abnormal` 时以 `GAUSS-52400` 中止。计划中将 OM 所需的 sysctl 和 limits 调整归入现有 `preinstall` 步骤，由 OM 完成设置和校验。 [gs_checkos 参数与检查项](https://docs.opengauss.org/zh/docs/7.0.0/tool_and_commandreference/gs_checkos.html)

仅在主机参数需锁定或 OM 的 SET 与已确认的主机基线冲突时，才考虑 `--skip-os-set`。将必需调整纳入既有的预安装准备动作，在调用 `gs_preinstall` 前完成并验证。

1. 将 `OG_HOST` 设为 XML 中的目标节点名。用所选介质的 `gs_checkos --help` 或 OM 日志核对实际检查口径。`A11` 在 openGauss 7.0.0 中对应网卡配置检查。确认该构建的预安装也排除此项后，使用相同参数读取各 `Abnormal` 项及其期望值。`Warning` 按告警记录。

   ```bash
   "$OG_OM_ROOT/script/gs_checkos" -i A -h "$OG_HOST" -X "$OG_XML" \
     --skip-item-num=A11 --detail -l "$OG_ROOT/installer-logs/checkos.log"
   ```

2. 将确认需调整的内核参数写入 `/etc/sysctl.d/95-opengauss.conf`。麒麟 V10 日志中实际检查的三项期望值为 `net.core.netdev_max_backlog=65535`、`net.ipv4.tcp_max_syn_backlog=65535`、`net.core.somaxconn=65535`。`kernel.shmall`、`kernel.shmmax` 逐项采用当前主机 `--detail` 输出的期望值。

   ```bash
   sysctl -p /etc/sysctl.d/95-opengauss.conf
   ```

3. CHECK 要求关闭 THP 时，将 `enabled` 和 `defrag` 均设为 `never`。

   ```bash
   printf '%s\n' never > /sys/kernel/mm/transparent_hugepage/enabled
   printf '%s\n' never > /sys/kernel/mm/transparent_hugepage/defrag
   ```

   CHECK 要求 `mq-deadline` 时，将 `OG_BLOCK_DEVICE` 设为数据库实际使用且支持该调度器的块设备名，再设置该设备。

   ```bash
   printf '%s\n' mq-deadline > "/sys/block/$OG_BLOCK_DEVICE/queue/scheduler"
   ```

   需要跨重启生效的调整按目标发行版选用受支持的 tuned、GRUB 或 systemd oneshot 配置，记录采用的方式。用相同的只读命令复查，确认 CHECK 无 `Abnormal` 后再进入预安装。

预安装步骤的 `OPENGAUSS_ADMIN_PASSWORD` 使用 `${env.OPENGAUSS_ADMIN_PASSWORD}` 引用任务凭据。校验通过后清除传给 `gs_preinstall` 的数据库密码变量，再准备 OS 用户和环境。数据库初始密码由后续 `gs_install` 设置。

#### 正式安装

前置步骤通过后，用与安装命令一致的登录方式检查 OM 环境、`GPHOME`、`GAUSSHOME` 和安装用户的访问权限。向 `execute` 传入 `--env-file`，文件权限为 `0600`。示例中的 `OG_INSTALL_PASSWORD` 通过 `${env.OPENGAUSS_ADMIN_PASSWORD}` 引用凭据。计划、XML、交付及日志摘要只记录引用。

切换到实际安装账户后，在调用 `gs_install` 前按“初始密码”规则校验 `OG_INSTALL_PASSWORD`。缺失、长度错误、含其他字符或缺少任一类时，立即以 `OPENGAUSS_PASSWORD_INVALID` 退出。错误只显示变量名和原因。

对支持非交互参数的介质，由 `gs_install` 将 `--pwpasswd` 传给初始化程序。示例的 `$OG_LOCALE` 取目标机可用且已确认的值。安装器自写日志按任务凭据要求限制访问。 [执行安装](https://docs.opengauss.org/zh/docs/7.0.0/installation_guide/executing_installation.html)

#### 两个步骤的命令示例

将下方 Bash 内容写入 `preinstall` 和 `install` 的实际 `command` 动作，并将各自的 `OG_STAGE` 设为 `preinstall` 和 `install`。两步都调用同一校验函数，任何一次校验失败立即终止对应动作。写入计划的 `argv` 时，按规划规范把 Bash 自己解析的 `${...}` 写成 `$${...}`。

为预安装声明 `rm` 和实际 `gs_preinstall` 的绝对路径。为正式安装声明 `rm`、`cat`、`runuser`、`/bin/bash` 和实际 `gs_install` 的绝对路径。将这些依赖写入各步骤的 `requires_commands`。

```bash
(
  set -euo pipefail
  set +x

  check_opengauss_password() (
    export LC_ALL=C
    shopt -u nocasematch
    key=$1
    password=${!key-}
    if [[ -z "$password" ]]; then
      error='is missing or empty'
    elif (( ${#password} < 8 || ${#password} > 15 )); then
      error='must be 8 to 15 characters'
    elif [[ "$password" == *[!A-Za-z0-9+]* ]]; then
      error='may contain only ASCII letters, digits and +'
    elif [[ "$password" != *[A-Z]* || "$password" != *[a-z]* ||
      "$password" != *[0-9]* || "$password" != *+* ]]; then
      error='must include an uppercase letter, a lowercase letter, a digit and +'
    else
      return 0
    fi
    printf 'OPENGAUSS_PASSWORD_INVALID: %s %s\n' "$key" "$error" >&2
    return 1
  )

  case "$OG_STAGE" in
    preinstall)
      marker="$OG_ROOT/preinstall.ok"
      rm -f -- "$marker"
      check_opengauss_password OPENGAUSS_ADMIN_PASSWORD
      unset OPENGAUSS_ADMIN_PASSWORD
      "$OG_GS_PREINSTALL" -U "$OG_OS_USER" -G "$OG_OS_GROUP" -X "$OG_XML" \
        --non-interactive -l "$OG_ROOT/installer-logs/preinstall.log"
      ;;
    install)
      marker="$OG_ROOT/install.ok"
      rm -f -- "$marker"
      {
        declare -f check_opengauss_password
        cat <<'INSTALL'
set -eu
set +x
check_opengauss_password OG_INSTALL_PASSWORD
export PGHOST="$5"
exec "$1" -X "$2" --gsinit-parameter="--locale=$3" \
  --gsinit-parameter="--pwpasswd=$OG_INSTALL_PASSWORD" -l "$4"
INSTALL
      } | runuser -u "$OG_OS_USER" -- /bin/bash -ls -- \
        "$OG_GS_INSTALL" "$OG_XML" "$OG_LOCALE" \
        "$OG_ROOT/installer-logs/install.log" "$OG_SOCKET_DIR"
      ;;
    *)
      printf '%s\n' 'OG_STAGE must be preinstall or install' >&2
      exit 1
      ;;
  esac
  : > "$marker"
)
```

### 业务库兼容模式

目标构建支持对应源库模式时，按源数据库选择业务库的 `DBCOMPATIBILITY`。未提供相应模式时跳过本项，按常规流程创建业务库并继续 SQL 适配。下表的三种建库语句分别表示三条路线，计划只采用已确认的一条，库名替换为实际业务库。Oracle 路线也显式指定 `A`。 [openGauss CREATE DATABASE](https://docs.opengauss.org/zh/docs/7.0.0/sql_reference/create_database.html)

| 源数据库 | 预期模式 | 建库语句 |
| --- | --- | --- |
| MySQL | `B` | `CREATE DATABASE target_db DBCOMPATIBILITY 'B';` |
| Oracle | `A`（默认模式） | `CREATE DATABASE target_db DBCOMPATIBILITY 'A';` |
| PostgreSQL | `PG` | `CREATE DATABASE target_db DBCOMPATIBILITY 'PG';` |

采用 `B` 时，介质准备阶段核对同版本 Dolphin 及其依赖文件，纳入所需的插件准备。openGauss 7.0.0 首次连接 B 库时自动加载 Dolphin，加载成功后才能连接。须验证实际业务库可连接，之后再初始化业务对象。 [Dolphin 安装与限制](https://docs.opengauss.org/zh/docs/7.0.0/extension_reference/extension_reference/plugin/dolphin.html)

在计划中将下列命令作为业务库准备步骤，置于实例安装之后、业务 SQL 之前。设置 `OG_BUSINESS_DB` 为已确认的库名，`OG_DB_COMPATIBILITY` 为对应的 `A`、`B` 或 `PG`。命令沿用实际安装账户及管理 socket，认证按任务已有配置提供。示例接受不超过 63 字节的小写字母、数字、下划线库名。

```bash
(
  set -euo pipefail
  export LC_ALL=C
  : "${OG_BUSINESS_DB:?Set the confirmed business database}"
  : "${OG_DB_COMPATIBILITY:?Set the confirmed source-compatible mode}"
  if [[ ! "$OG_BUSINESS_DB" =~ ^[a-z_][a-z0-9_]{0,62}$ ]]; then
    printf '%s\n' 'Invalid OG_BUSINESS_DB for this example' >&2
    exit 1
  fi
  case "$OG_DB_COMPATIBILITY" in
    A|B|PG) ;;
    *) printf '%s\n' 'Expected OG_DB_COMPATIBILITY=A, B or PG' >&2; exit 1 ;;
  esac
  gsql_db() {
    local database=$1
    shift
    runuser -u "$OG_OS_USER" -- env \
      LD_LIBRARY_PATH="$OG_APP_PATH/lib" PGHOST="$OG_SOCKET_DIR" \
      "$OG_APP_PATH/bin/gsql" -X -d "$database" -p "$OG_PORT" \
      -v ON_ERROR_STOP=1 "$@"
  }
  mode_query="SELECT datcompatibility FROM pg_database WHERE datname = '$OG_BUSINESS_DB';"
  actual=$(gsql_db postgres -t -A -c "$mode_query")
  if [[ -z "$actual" ]]; then
    gsql_db postgres -c \
      "CREATE DATABASE \"$OG_BUSINESS_DB\" DBCOMPATIBILITY '$OG_DB_COMPATIBILITY';"
  fi
  actual=$(gsql_db "$OG_BUSINESS_DB" -t -A -c \
    "SELECT datcompatibility FROM pg_database WHERE datname = current_database();")
  if [[ "$actual" != "$OG_DB_COMPATIBILITY" ]]; then
    printf 'Database %s compatibility mismatch: expected %s, found %s\n' \
      "$OG_BUSINESS_DB" "$OG_DB_COMPATIBILITY" "$actual" >&2
    exit 1
  fi
  printf 'COMPATIBILITY_OK %s %s\n' "$OG_BUSINESS_DB" "$actual"
)
```

如需指定 OWNER、编码和 locale，在新建语句中加入已确认的参数。已有库模式冲突时，停止业务初始化，展示现有对象和影响，再按确认方案处理。兼容模式的作用对象为应用实际连接的业务库。

采用兼容模式时，使用业务库连接，以 `gsql -X -t -A -v ON_ERROR_STOP=1` 查询库名和模式，并用完整输出断言预期值。例如，MySQL 路线的 `target_db` 期望输出为 `target_db|B`，可使用 `stdout_regex: "(?m)^target_db\\|B$"`。可在 `adaptation.database_compatibility` 记录模式、`scope: "database"`、实际库名及对应步骤和查询引用。

```sql
SELECT datname || '|' || datcompatibility
FROM pg_database
WHERE datname = current_database();
```

查询值取自目标业务库的系统目录，验收时同时确认库名和模式。 [PG_DATABASE 字段](https://docs.opengauss.org/zh/docs/7.0.0/database_reference/pg_database.html)

### 验收与服务接管

1. 用安装用户和已确认环境运行实际 `gs_om -t status`，核对集群处于 `Normal`。分别验证进程对应当前任务的数据目录及端口监听符合计划。
2. 用实际 `gsql` 和认证方式连接初始库 `postgres`，核对可用性和完整版本。按任务要求用应用账户验证真实查询、权限、扩展、驱动及业务链路。

```sql
SELECT 1;
SELECT version();
```

从自动化步骤直接调用数据库客户端时，显式设置与部署一致的运行库、用户和连接参数。下面以实例的本地管理 socket 为例。应用侧验收使用实际上线的驱动、网络地址和角色另行验证。

```bash
runuser -u "$OG_OS_USER" -- env \
  LD_LIBRARY_PATH="$OG_APP_PATH/lib" PGHOST="$OG_SOCKET_DIR" \
  "$OG_APP_PATH/bin/gsql" -d postgres -p "$OG_PORT" -v ON_ERROR_STOP=1 -c 'SELECT version();'
```

需要服务接管和开机启动时，按确认的独立服务名和绝对单元文件路径注册。只停止当前任务先前启动的实例，启动该服务后复测状态、端口和 SQL。

扩展、索引或 JDBC 适配按 `references/planning.md` 的“业务扩展与应用适配”及目标版本的实际能力验收。OM 状态异常而 SQL 可用时，先检查管理状态和连接环境。改用其他单机管理方式时，按 `references/recovery-and-delivery.md` 处理验收变更。

可沿用附件的 oneshot 单元结构。将账户、`gs_om` 路径和 `PGHOST` 替换为实际安装值，核对登录环境后再写入计划批准的服务文件。

```ini
[Unit]
Description=openGauss standalone instance
After=network.target

[Service]
Type=oneshot
RemainAfterExit=yes
User=omm
Group=dbgrp
ExecStart=/bin/bash -lc "export PGHOST=/tmp/og_dbCluster_15400; exec '${component}/om/script/gs_om' -t start"
ExecStop=/bin/bash -lc "export PGHOST=/tmp/og_dbCluster_15400; exec '${component}/om/script/gs_om' -t stop"
TimeoutStartSec=300
TimeoutStopSec=300

[Install]
WantedBy=multi-user.target
```

### 修复与恢复

检查点保留已成功的下载、准备和预安装。安装器也可能记录自己的安装阶段。发生中断或遇到 `GAUSS-50201` 时，核对安装日志、版本目录、数据目录和进程，再决定从何处继续。实例已监听但 OM 状态仍异常时，检查实例日志、安装账户、`PGHOST`、实际 socket 路径和应用 SQL。修复后按计划复验。验收标准变化时，记录用户对该变更的决定。

| 现象 | 优先检查 |
| --- | --- |
| 业务库已存在且模式不符，或模式配置失败 | 核对源数据库、选定模式与实际业务库，按“业务库兼容模式”查询 `pg_database.datcompatibility`。保留原库与成功步骤，确认处理方案后恢复业务库准备。 |
| B 库创建后无法连接 | 检查与服务端构建一致的 Dolphin 及依赖，核对首次加载日志和目标库模式，修复后重新连接并查询模式，再执行业务初始化。 |
| `GAUSS-51405` | 按日志和所选 OM 介质的依赖清单确认缺少的 RPM 及 Java 检测口径。 |
| `GAUSS-52400`、`Set and check OS parameter` 失败，`gs_checkos -i A` 报 `Abnormal` | 查看 `gs_checkos -i A --skip-item-num=A11 --detail` 的阻塞项与期望值，核对实际预安装命令是否误加 `--skip-os-set`。常规新装按标准命令由 OM 运行 SET 后重新检查。确需保留该选项时，按“预安装”中的主机基线场景先处理异常项。 |
| `GAUSS-51248` | 实际主机名、`/etc/hostname`、`/etc/hosts` 与 XML 的节点及 IP 是否一致。 |
| `GAUSS-51258` 或 `GAUSS-51236` | 介质支持的 XML 字段、单节点拓扑和 CM 要求。 |
| `GAUSS-50217`、`Failed to decompress version.cfg` | 核对 `script/..` 中实际选定的 Server 归档与配套 `.sha256`，检查归档内的 `./version.cfg` 和本机 bzip2 解包能力。 |
| `GAUSS-50202`、程序目录父目录非空或不可写 | 核对 `gaussdbAppPath` 父目录、实际安装账户的写入和进入权限，以及 `app → app_<hash>` 的链接位置。 |
| `GAUSS-50200`、`app already exists` 或 `The $GAUSSHOME is not exist`，预安装在 `createDirs` 中止 | 核对 `prepare-instance` 是否误建了真实 `app` 目录。按实际 XML 确认 `$OG_APP_PATH` 是本任务误建的专用绝对路径，核实其为真实目录且无已部署实例、有效制品或数据，再用 `rm -rf -- "$OG_APP_PATH"` 清理该目录。保留本轮已成功步骤的定义，用 `resume-preview` 核对 `skip_successful_steps`，再用 `execute --resume` 重跑失败的 `preinstall`。修正供下一次新装使用的 spec，交由 OM 创建集群目录。 |
| OS 版本不支持或 Python/运行库加载失败 | 重新核对目标发行版、实际构建、依赖 ABI 和安装用户的有效环境。 |
| `GAUSS-50219`、`Failed to obtain --pwpasswd`、`illegal characters` | 检查安装账户收到的 `OG_INSTALL_PASSWORD`，按“初始密码”校验并按下方流程恢复 `install`。 |
| `GAUSS-50322`、`Invalid password, the length exceed 15` | 按“初始密码”规则核对 `OPENGAUSS_ADMIN_PASSWORD` 与安装账户收到的 `OG_INSTALL_PASSWORD`。 |
| `GAUSS-50322`、`gs_guc` 缺少 `libreadline.so.7` 或报 `undefined symbol: UP` | 核对实际 Server 包的 `lib/` 是否含 readline 7、history 7 的真实文件和链接，验证 ncurses/tinfo 的 ABI 与符号解析。按兼容介质步骤在预安装前完成补库与配对摘要。 |
| `Unix-domain socket path ... is too long` | 从实际 XML 取目录和端口，重新校验 `.s.PGSQL.<port>` 完整路径。换用独立短路径，同步核对预安装 XML、实例的 `unix_socket_directory` 和 `omm` 的 `PGHOST`。 |
| 预安装临时目录不一致、权限错误或 socket 被占用 | 核对旧预安装记录、当前 XML、`/tmp` 的访问权限及实例短目录的所有者。确认实例已停止、旧 socket 无进程占用后，按下文清理本实例的旧临时目录和 socket，再使用同一份 XML 重试。 |
| `gs_om` 找不到或 SQL 验收失败 | 核对实际工具路径、安装账户的环境、实例状态、端口和认证方式。直接调用 `gsql` 报运行库缺失时，检查安装后程序目录的 `lib/` 与调用进程的 `LD_LIBRARY_PATH`。 |

#### 清理旧 socket

1. 根据旧 XML 和实际端口定位本实例的旧临时目录。确认实例及相关安装进程已停止、socket 无占用。
2. 清理该目录中残留的 `.s.PGSQL.<port>` 和 `.lock` 文件，保留续跑所需的安装器状态及日志。旧目录已废弃且为空时可移除。
3. 准备新的短目录，检查长度及权限。路径与上次预安装记录不一致时，按安装器状态重新准备预安装。后续安装使用同一份新 XML，并同步 `omm` 的 `PGHOST`。

确需卸载时，先识别本次实例的进程、服务和专属路径，核对实际 `gs_uninstall` 的影响范围。清理由单独的已授权步骤处理。

#### 恢复密码字符校验失败

在原任务中确认失败步骤为 `install`，查看日志是否指向 `--pwpasswd` 的非法字符。按“初始密码”更新原任务凭据文件中的 `OPENGAUSS_ADMIN_PASSWORD`。失败动作使用旧校验命令时，只更新该动作，保留成功的介质准备、`preinstall` 和原检查点。

将原任务计划与凭据文件的绝对路径分别设为 `OG_PLAN` 和 `OG_ENV_FILE`。先预览恢复，确认返回 `COMPATIBLE`，并核对 `skip_successful_steps`。

```bash
python3 "$FRESH_INSTALL_CLI" resume-preview --plan "$OG_PLAN"
```

预览通过后执行下方命令。执行器跳过成功步骤，从失败的 `install` 恢复，在校验新密码后重试 `gs_install`。

```bash
python3 "$FRESH_INSTALL_CLI" execute --plan "$OG_PLAN" \
  --env-file "$OG_ENV_FILE" --yes --resume --summary
```

## 阶段 5 结果交付

在结果汇总及同轮证据中记录版本、构建、实例、实际端口、软件和数据目录的绝对路径、运行用户及验收结果。交付方式见 `references/recovery-and-delivery.md` 的阶段 5。
