# DevKit CLI 下载与安装

> DevKit 缺失时，依据阶段 3 直接决定或统一委托自动选择在工作目录下载安装，按[无人值守规则](../../SKILL.md#35-无人值守执行)先记录问题、选项和选择，再执行并补结果。无需单独下载确认；可复用已有可用路径或有访问权限的远程环境。实际无法准备可用工具时，按[阶段 4 扫描门控](../SKILL.md#401-定位-devkit-工具)登记缺口并继续独立工作。

## 下载步骤

### 1. 从华为云镜像站获取最新 DevKit CLI 包

```bash
# DevKit CLI 下载页面
# 官方文档：https://www.hikunpeng.com/developer/devkit

# 动态匹配最新 DevKit-CLI-*-Linux-Kunpeng.tar.gz
DEVKIT_DOWNLOAD_URL="https://mirrors.huaweicloud.com/kunpeng/archive/kunpengdevkit/portingadvisor/"
# 具体下载地址请参考鲲鹏 DevKit 官方文档获取最新版本链接

# 下载到工作目录
mkdir -p $WORK_DIR/devkit
cd $WORK_DIR/devkit

# 下载 DevKit CLI 包（替换为实际最新版本链接）
wget -q "<DevKit-CLI 下载链接>" -O DevKit-CLI-Linux-Kunpeng.tar.gz

# 解压
tar -xzf DevKit-CLI-Linux-Kunpeng.tar.gz

# 查找 devkit 可执行文件
DEVKIT=$(find $WORK_DIR/devkit -name "devkit" -type f | head -1)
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

> **注意**：DevKit CLI 为鲲鹏原生二进制，**仅在 aarch64 环境上可运行**。如果当前在 x86 环境上：
> - 方案一：SSH 到鲲鹏服务器执行 DevKit 扫描
> - 方案二：使用 DevKit 的 x86 版本（如官方提供）
> 以上方案由阶段 3 直接决定或后续按统一委托自动选择；所需真实访问权限及资源必须可用。缺少可运行环境时记录未完成项，不能绕过扫描门控。

如果 `--version` 验证失败：
1. 检查下载文件是否完整（`ls -la DevKit-CLI-Linux-Kunpeng.tar.gz`）
2. 检查解压是否成功（`ls -la`）
3. 检查文件架构（`file $DEVKIT`，应输出 `ELF 64-bit LSB executable, ARM aarch64`）
4. 检查执行权限（`chmod +x $DEVKIT`）
5. 若仍失败，登记实际失败原因、工具路径及恢复条件。扫描门控未满足的修改留在未完成状态。

## DevKit Go 扫描参数说明

DevKit 源码迁移扫描支持 Go 语言，关键参数：

| 参数 | 说明 | Go 项目取值 |
|------|------|------------|
| `-i/--input-path` | 待扫描源码路径 | `$PROJECT_ROOT` |
| `-s/--source-type` | 源码类型 | `go`（纯 Go）；`go,c,c++,asm`（含 CGO） |
| `-b/--build-cmd` | 构建命令 | go mod 项目可不传或传 `other` |
| `-r/--rule` | 扫描规则 | `all`（扫描所有问题类型） |
| `-o/--output-path` | 报告输出路径 | `$DEVKIT_REPORT_DIR` |

> **多类型扫描**：如果项目同时包含 Go 代码和 CGO 的 C 代码，使用 `-s go,c,c++,asm` 可同时扫描所有源码类型。
