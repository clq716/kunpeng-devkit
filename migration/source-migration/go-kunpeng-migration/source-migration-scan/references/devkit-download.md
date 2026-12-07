# DevKit CLI 下载与安装

> 仅当 `preflight.json` 中 `devkit_required == true` 且在阶段 3 获得用户授权后，再按以下步骤下载安装鲲鹏 DevKit CLI。
>
> 本地优先：目标环境为离线或弱网时，先使用用户提供的安装包或按 [离线依赖预检清单](../../references/offline-dependencies.md) 预下载的 tarball，镜像下载仅作兜底；不得在迁移中途临时下载。

## 下载步骤

### 1. 从华为云镜像站获取最新 DevKit CLI 包

```bash
# DevKit CLI 下载页面
# 官方文档：https://www.hikunpeng.com/developer/devkit

# 华为云镜像目录（2026-11 实测可达；历史路径 kunpeng/archive/kunpengdevkit/ 已下线）
DEVKIT_MIRROR_DIR="https://mirrors.huaweicloud.com/kunpeng/archive/DevKit/Packages/"
# 具体版本文件名以镜像目录列表或鲲鹏 DevKit 官方文档为准（DevKit-CLI-*-Linux-Kunpeng.tar.gz）

# 下载到机器级目录（每台机器安装一次，之后所有任务复用；已登记时先运行 tool_registry.py list 核对）
DEVKIT_HOME=/opt/kunpeng-migration/devkit
mkdir -p "$DEVKIT_HOME" && cd "$DEVKIT_HOME"

# 下载 DevKit CLI 包（替换为实际最新版本链接）
wget -q "<DevKit-CLI 下载链接>" -O DevKit-CLI-Linux-Kunpeng.tar.gz

# 解压
tar -xzf DevKit-CLI-Linux-Kunpeng.tar.gz

# 查找 devkit 可执行文件并登记，之后的预检与各阶段直接复用
DEVKIT=$(find "$DEVKIT_HOME" -name "devkit" -type f | head -1)
python3 -B "$SKILL_DIR/scripts/tool_registry.py" register --key devkit --path "$DEVKIT"
echo "DEVKIT=$DEVKIT"
```

### 2. 验证安装

```bash
# 确认架构为 aarch64（DevKit CLI 需在鲲鹏环境运行）
file $DEVKIT

# 验证版本
$DEVKIT --version
```

### 3. 如果在 x86 环境上

> DevKit CLI 为鲲鹏原生二进制，仅在 aarch64 环境可运行。如果当前在 x86 环境：
> - 方案一：SSH 到鲲鹏服务器执行 DevKit 扫描
> - 方案二：使用 DevKit 的 x86 版本（如官方提供）
> - 方案三：跳过 DevKit 扫描，手动分析源码（可能遗漏问题）

如果 `--version` 验证失败：
1. 检查下载文件是否完整（`ls -la DevKit-CLI-Linux-Kunpeng.tar.gz`）
2. 检查解压是否成功（`ls -la`）
3. 检查文件架构（`file $DEVKIT`，应输出 `ELF 64-bit LSB executable, ARM aarch64`）
4. 检查执行权限（`chmod +x $DEVKIT`）
5. 若仍失败，向用户报告失败原因并请求处理

## DevKit Go 扫描参数说明

DevKit 源码迁移扫描支持 Go 语言，关键参数：

| 参数 | 说明 | Go 项目取值 |
|------|------|------------|
| `-i/--input-path` | 待扫描源码路径 | `$PROJECT_ROOT` |
| `-s/--source-type` | 源码类型 | `go`（纯 Go）；`go,c,c++,asm`（含 CGO） |
| `-b/--build-cmd` | 构建命令 | 按阶段 1 主构建系统取值（go mod 项目传 `other`） |
| `-r/--rule` | 扫描规则 | `all`（扫描所有问题类型） |
| `-o/--output-path` | 报告输出路径 | `$DEVKIT_REPORT_DIR` |

> 多类型扫描：项目同时包含 Go 代码和 CGO 的 C 代码时，使用 `-s go,c,c++,asm` 可同时扫描所有源码类型。
