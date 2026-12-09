# DevKit CLI 下载与安装

> 阶段 1 的 `tool_installer.py` 在 `preflight.json` 的 `devkit_required == true` 且未探测到 DevKit CLI 时，按 [tool-sources.json](../assets/tool-sources.json) 自动下载、安装并登记。本页是自动安装失败、离线预下载或需要手动补装时的操作步骤。
>
> 本地优先：目标环境为离线或弱网时，先使用用户提供的安装包或按 [离线依赖预检清单](offline-dependencies.md) 预下载的 tarball，镜像下载仅作兜底；不得在迁移中途临时下载。版本、架构与校验的通用要求见 [download-verification.md](download-verification.md)。

## 下载步骤

### 1. 两种官方包，按需要选

| 方式 | 资产 | 说明 |
| :--- | :--- | :--- |
| 官方完整包（推荐） | `DevKit-All-<版本>-Linux-Kunpeng.tar.gz` | 外层包含内层 `*.tar.gz`、`.cms` 签名、`.crl`、`<包名>.txt`（内含 `SHA256-Digest`）与 `install.sh`；已核实 25.3.0 的内层摘要为 `c245aaf68550cfa6a136d4757ffcc3d3cd6df7c23eb2aa747d116429d712c0ce`，外层 1347924539 字节，`install.sh` 要求约 2 GB 空间与 aarch64 |
| 单工具包 | `DevKit-CLI-<版本>-Linux-Kunpeng.tar.gz` | 只要 DevKit CLI 扫描时用；镜像未发布校验和，需自行 `sha256sum` 留档 |

```bash
# 完整包：校验摘要后用官方脚本安装
tar -xzf DevKit-All-25.3.0-Linux-Kunpeng.tar.gz && cd DevKit-All-25.3.0-Linux-Kunpeng
grep SHA256-Digest DevKit-All-25.3.0-Linux-Kunpeng.tar.gz.txt   # 与内层包实际摘要比对
sha256sum DevKit-All-25.3.0-Linux-Kunpeng.tar.gz
./install.sh
```

### 2. 钉死版本与文件名后从华为云镜像站下载

镜像目录 `https://mirrors.huaweicloud.com/kunpeng/archive/DevKit/Packages/Kunpeng_DevKit/` 下同时有 `Linux-Kunpeng`（aarch64）与 `Linux-x86-64` 两种包，已核实的文件名如下（换版本时先列目录确认，不要写「最新版」）：

| 版本 | aarch64 包 | x86-64 包 |
| :--- | :--- | :--- |
| 25.3.0 | `DevKit-CLI-25.3.0-Linux-Kunpeng.tar.gz` | `DevKit-CLI-25.3.0-Linux-x86-64.tar.gz` |
| 25.1.0 | `DevKit-CLI-25.1.0-Linux-Kunpeng.tar.gz` | `DevKit-CLI-25.1.0-Linux-x86-64.tar.gz` |
| 26.2.RC1 | `DevKit-CLI-26.2.RC1-Linux-Kunpeng.tar.gz` | `DevKit-CLI-26.2.RC1-Linux-x86-64.tar.gz` |

```bash
DEVKIT_MIRROR="https://mirrors.huaweicloud.com/kunpeng/archive/DevKit/Packages/Kunpeng_DevKit"
DEVKIT_PKG="DevKit-CLI-25.3.0-Linux-Kunpeng.tar.gz"      # 按主机架构选 Kunpeng 或 x86-64
DEVKIT_HOME=/opt/kunpeng-migration/tools/devkit
sudo mkdir -p "$DEVKIT_HOME" && cd "$DEVKIT_HOME"
sudo wget -q "${DEVKIT_MIRROR}/${DEVKIT_PKG}" -O "$DEVKIT_PKG"
sudo tar -xzf "$DEVKIT_PKG"

# 找到 devkit 可执行文件并登记，之后的预检与各阶段直接复用
DEVKIT=$(find "$DEVKIT_HOME" -name "devkit" -type f | head -1)
python3 -B "$SKILL_DIR/scripts/tool_registry.py" register --key devkit --path "$DEVKIT"
echo "DEVKIT=$DEVKIT"
```

镜像目录可用 `curl -s ${DEVKIT_MIRROR}/` 列出，官方文档见 https://www.hikunpeng.com/developer/devkit 。

### 3. 验证安装

```bash
# 架构必须与主机一致（aarch64 主机用 Linux-Kunpeng 包）
uname -m && file "$DEVKIT"

# 版本与可用性
"$DEVKIT" --version
```

### 4. 在 x86 环境与安装排错

镜像同时提供 `Linux-x86-64` 包，x86 主机应下载对应包，不要拿 aarch64 包硬跑；无可用环境时跳过并改为手工静态排查（存在漏检风险），并把这一选择登记为 `env_devkit=skip_devkit`。

`--version` 失败时依次排查：下载包完整性（`ls -la "$DEVKIT_PKG"`）、解压目录结构、`file "$DEVKIT"` 是否为 `ELF 64-bit LSB executable, ARM aarch64`（或 x86-64）、是否赋予可执行权限（`chmod +x "$DEVKIT"`）；仍失败则向用户报告原因请求处理。

## DevKit Go 扫描参数说明

DevKit 源码迁移扫描支持 Go 语言，关键参数：

| 参数 | 说明 | Go 项目取值 |
|------|------|------------|
| `-i/--input-path` | 待扫描源码路径 | `$PROJECT_ROOT` |
| `-s/--source-type` | 源码类型 | `go,c,c++,asm`（含 CGO/C/C++；本流程纯 Go 项目默认跳过 DevKit，仅显式需要扫描纯 Go 时传 `go`） |
| `-b/--build-cmd` | 构建命令 | 按阶段 1 主构建系统取值（go mod 项目传 `other`） |
| `-r/--rule` | 扫描规则 | `all`（扫描所有问题类型） |
| `-o/--output-path` | 报告输出路径 | `$DEVKIT_REPORT_DIR` |

> 多类型扫描：项目同时包含 Go 代码和 CGO 的 C 代码时，使用 `-s go,c,c++,asm` 可同时扫描所有源码类型。
