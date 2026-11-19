# 构建工具下载链接参考

本文档提供 Go 项目构建工具的版本号、官方下载链接和内部定制版下载链接。依据阶段 3 直接决定或统一委托使用；优先匹配项目实际版本和发行方，不因链接可用而替换工具链。项目 Go 的下载条件见下节。其他工具缺失时按[无人值守规则](../../SKILL.md#35-无人值守执行)自动选择、记录并非交互准备，不因缺逐项确认而停止；真实权限、来源或输入缺口才记为未完成。

> 下载链接格式说明：`<version>` 需替换为实际版本号。

---

## Go 工具链

先按 [Go 版本与能力边界](../../references/go-version-capabilities.md) 检查本机对应版本及较高兼容版本。只有均不可用且获得用户下载确认后，才在工作目录准备选定的 SDK。官方包从 [Go 下载目录](https://go.dev/dl/) 选择对应版本和运行架构；定制发行版使用项目已有来源，不能用同版本号官方包静默替换。

依据阶段 3 直接决定或统一委托自动选择并记录同版本工具链准备方案后执行。包下载到 `$WORK_DIR/downloads/`，校验发布方给出的摘要，解压到 `$WORK_DIR/build/toolchains/<发行方>-<完整版本>-<架构>/` 的独立空目录。已有目录核对来源和版本后复用，不覆盖 `/usr/local/go`，不改全局 PATH 或系统配置。

记录实际 `bin/go` 的绝对路径为 `PROJECT_GO`，通过 `GOTOOLCHAIN=local "$PROJECT_GO" version` 核实；版本或发行方不符时停止使用该候选。下载完成后重新运行阶段 1 的本机选择器，记录最终选用的 SDK。阶段 4/5 使用该路径，Make/Bazel/Blade 的内部工具链选择也须一致。独立生成工具可以使用单独环境，但项目的 `go`/`toolchain` 声明保持不变，实际编译器沿用已选 SDK。

项目未要求多版本时不安装版本矩阵。缺少发布包、兼容依赖或工具能力时记录缺口，不下载“最新版”绕过。

> **交叉编译说明**：Go 工具链运行架构须匹配当前执行机；`GOARCH` 指定产物架构。CGO 交叉编译还需要对应的 C 编译器和目标库。

---

## CGO 交叉编译器（aarch64-linux-gnu-gcc）

当 Go 项目使用 CGO（`import "C"`）且需要在 x86 环境上交叉编译 arm64 产物时，需要 C 交叉编译器 `aarch64-linux-gnu-gcc`。

> **注意**：如果在鲲鹏（arm64）服务器上原生编译，**无需**交叉编译器，直接使用系统 `gcc` 即可。仅在 x86 上交叉编译 CGO 项目时才需要安装此工具。

| 工具 | 包名（CentOS/RHEL） | 包名（Ubuntu/Debian） |
|------|---------------------|----------------------|
| C 交叉编译器 | `gcc-aarch64-linux-gnu` | `gcc-aarch64-linux-gnu` |
| C++ 交叉编译器 | `gcc-c++-aarch64-linux-gnu` | `g++-aarch64-linux-gnu` |

**安装方式：**

```bash
# CentOS/RHEL
yum -y install gcc-aarch64-linux-gnu gcc-c++-aarch64-linux-gnu

# Ubuntu/Debian
DEBIAN_FRONTEND=noninteractive apt-get -y install gcc-aarch64-linux-gnu g++-aarch64-linux-gnu

# 验证
aarch64-linux-gnu-gcc --version
aarch64-linux-gnu-g++ --version
```

**使用方式（CGO 交叉编译）：**

```bash
CGO_ENABLED=1 GOOS=linux GOARCH=arm64 \
  CC=aarch64-linux-gnu-gcc \
  CXX=aarch64-linux-gnu-g++ \
  go build -o bin/app ./cmd/app
```

---

## Bazel

Go 项目使用 Bazel 时通常配合 `rules_go`。Bazel 的 arm64 版本可直接从官方下载。

| 版本号 | 官方下载链接（arm64） | 内部定制版下载链接（arm64） |
|--------|----------------------|---------------------------|
| 0.24.1 | `https://github.com/bazelbuild/bazel/releases/download/0.24.1/bazel-0.24.1-linux-arm64` | <!-- 内部定制版链接待补充 --> |
| 4.0.0  | `https://github.com/bazelbuild/bazel/releases/download/4.0.0/bazel-4.0.0-linux-arm64` | <!-- 内部定制版链接待补充 --> |
| 6.0.0  | `https://github.com/bazelbuild/bazel/releases/download/6.0.0/bazel-6.0.0-linux-arm64` | <!-- 内部定制版链接待补充 --> |

**安装方式：**

```bash
BAZEL_VERSION="<版本号>"
# 优先使用内部定制版
DOWNLOAD_URL="<从上表选取链接>"
BAZEL_BIN="$WORK_DIR/build/toolchains/bazel-${BAZEL_VERSION}/bazel"
mkdir -p -- "$(dirname -- "$BAZEL_BIN")"
wget "$DOWNLOAD_URL" -O "$BAZEL_BIN" && chmod +x "$BAZEL_BIN" && "$BAZEL_BIN" --version
```

> **rules_go**：以项目当前规则、Go SDK 注册和已知兼容范围核对 arm64 配置。确需变更时按阶段 3 直接决定或统一委托选择兼容项目 Go 的固定版本，不默认升级到最新规则或 SDK。详见阶段 5 案例库 VERSION-04。

---

## Blade

Blade 构建系统支持 Go 目标（`go_library` / `go_binary`）。Blade 2.0 起支持 arm64 架构和 Python3。

| 版本号 | 官方下载链接 | 内部定制版下载链接 |
|--------|-------------|-------------------|
| 3.0（最新） | `https://github.com/blade-build/blade-build/releases/latest` | <!-- 内部定制版链接待补充 --> |
| 2.0（最新） | `https://github.com/blade-build/blade-build/releases/tag/v2.0` | <!-- 内部定制版链接待补充 --> |

> **注意**：先核对项目实际 Blade 版本/规则与 arm64 配置；确有缺口时按阶段 3 直接决定或统一委托准备兼容项目 Go 的固定版本。上表仅为来源参考，不能按“最新”安装或隐式切换 Go SDK。

**安装方式：**

```bash
# 优先使用内部定制版
DOWNLOAD_URL="<从上表选取链接>"
wget "$DOWNLOAD_URL" -O "$WORK_DIR/downloads/blade.zip"
# 在新版副本中应用已确认的 Blade 版本
cp "$WORK_DIR/downloads/blade.zip" <新版副本中的blade zip包路径>
# 验证
python3 -m blade --version
```

---

## Make

Make 是 Go 项目常用的构建封装工具（在 Makefile 中封装 `go build` 命令）。大多数 Linux 发行版自带 Make。

| 工具 | 包名（CentOS/RHEL） | 包名（Ubuntu/Debian） |
|------|---------------------|----------------------|
| Make | `make` | `make` |

**安装方式：**

```bash
# CentOS/RHEL
yum -y install make

# Ubuntu/Debian
DEBIAN_FRONTEND=noninteractive apt-get -y install make

# 验证
make --version
```

---

## 链接选取规则

环境检测与安装流程按以下规则选取下载链接：

1. **优先使用内部定制版链接**：如果内部定制版链接已填写（非注释状态），使用内部定制版
2. **回退到官方链接**：如果内部定制版链接为空，使用官方下载链接
3. **链接不可用时的处理**：记录来源和失败原因，按已有授权使用备选来源。无可用来源时在最终报告说明影响，不自行更换项目版本或发行方
