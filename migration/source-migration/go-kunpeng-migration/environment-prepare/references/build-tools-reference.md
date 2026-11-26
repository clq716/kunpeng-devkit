# 构建工具下载链接参考

本文档提供 Go 项目构建工具的版本号、官方下载链接和内部定制版下载链接。环境检测与安装流程优先使用内部定制版链接，如无内部定制版则使用官方链接。

> 下载链接格式说明：`<version>` 需替换为实际版本号。
>
> **国内镜像约定（2026-11 实测）**：`go.dev`、`proxy.golang.org`、`github.com` releases 直连在国内网络不可达或极慢。替换规则——Go tarball：`https://mirrors.aliyun.com/golang/`（首选，实测 200）或官方中国镜像 `https://golang.google.cn/dl/`；github releases：链接前加代理前缀 `https://ghfast.top/` 或 `https://gh-proxy.com/`（第三方代理有时效性，失效时更换）。下表官方链接保留原值，**实际执行 wget/curl 时按本约定替换**；`go mod download`/`go install` 一律显式加 `GOPROXY=https://goproxy.cn,https://goproxy.io`。

---

## Go 工具链

Go 工具链是 Go 项目的核心编译工具。Go 官方提供 arm64（aarch64）原生二进制，原生支持交叉编译。

| 版本号 | 官方下载链接（arm64，国内执行用阿里云镜像） | 内部定制版下载链接（arm64） |
|--------|----------------------|---------------------------|
| 1.21.5 | `https://mirrors.aliyun.com/golang/go1.21.5.linux-arm64.tar.gz` | <!-- 内部定制版链接待补充 --> |
| 1.20.14 | `https://mirrors.aliyun.com/golang/go1.20.14.linux-arm64.tar.gz` | <!-- 内部定制版链接待补充 --> |
| 1.19.10 | `https://mirrors.aliyun.com/golang/go1.19.10.linux-arm64.tar.gz` | <!-- 内部定制版链接待补充 --> |

> **版本说明**：以上为参考版本，Go 官方会持续更新。如需获取最新版本，可访问 `https://mirrors.aliyun.com/golang/` 或 `https://golang.google.cn/dl/` 查看可用版本列表（与 go.dev/dl 版本同步）。

**安装方式：**

```bash
GO_VERSION="<版本号，如 1.21.5>"
# 优先使用内部定制版
DOWNLOAD_URL="<从上表选取链接>"

# 下载并解压到 /usr/local/go
wget ${DOWNLOAD_URL} -O /tmp/go-${GO_VERSION}-linux-arm64.tar.gz
sudo rm -rf /usr/local/go
sudo tar -C /usr/local -xzf /tmp/go-${GO_VERSION}-linux-arm64.tar.gz

# 配置环境变量（建议写入 /etc/profile.d/go.sh 以便全局生效）
sudo tee /etc/profile.d/go.sh > /dev/null <<EOF
export GOROOT=/usr/local/go
export GOPATH=\$HOME/go
export PATH=\$GOROOT/bin:\$GOPATH/bin:\$PATH
EOF
source /etc/profile.d/go.sh

# 验证
go version
# 期望输出：go version go<版本号> linux/arm64
go env GOOS GOARCH GOROOT GOPATH
```

### 多版本共存

如需在同一台 arm64 机器上安装多个 Go 版本，可将其分别安装到不同目录，通过 `GOROOT` 环境变量切换：

```bash
# 示例：安装 Go 1.21 和 Go 1.19 到不同目录
sudo tar -C /opt -xzf go1.21.5.linux-arm64.tar.gz
sudo mv /opt/go /opt/go-1.21.5

sudo tar -C /opt -xzf go1.19.10.linux-arm64.tar.gz
sudo mv /opt/go /opt/go-1.19.10

# 切换到 Go 1.21
export GOROOT=/opt/go-1.21.5
export PATH=$GOROOT/bin:$PATH
go version  # go version go1.21.5 linux/arm64
```

> **GOTOOLCHAIN 自动切换（Go 1.21+）**：系统 Go ≥ 1.21 时，`GOTOOLCHAIN=go<版本> go build ...` 可按需自动下载并使用指定版本工具链，无需手动安装多版本。**注意**：工具链下载走模块代理，国内网络必须显式 `GOPROXY=https://goproxy.cn,https://goproxy.io`，否则默认 proxy.golang.org 超时；完全离线时改用预下载 tarball（见 [离线依赖预检](../../references/offline-dependencies.md)）。环境准备阶段优先用该机制满足版本要求（见 environment-prepare/SKILL.md §3.4），手动多版本安装仅在系统 Go < 1.21 或需离线固定工具链时使用。

> **交叉编译说明**：Go 原生支持交叉编译。安装 arm64 版 Go 后，可直接在 arm64 上交叉编译 amd64 产物（`GOARCH=amd64 go build`），反之亦然。但 CGO 交叉编译需要对应的 C 交叉编译器（见下方）。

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
yum install gcc-aarch64-linux-gnu gcc-c++-aarch64-linux-gnu

# Ubuntu/Debian
apt-get install gcc-aarch64-linux-gnu g++-aarch64-linux-gnu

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

> **国内下载**：github releases 直连不可达时，在上表链接前加代理前缀（2026-11 实测可达：`https://ghfast.top/`、`https://gh-proxy.com/`；第三方代理有时效性，失效时更换），如 `wget https://ghfast.top/https://github.com/bazelbuild/bazel/releases/download/6.0.0/bazel-6.0.0-linux-arm64`。Blade 的 github 链接同理。

**安装方式：**

```bash
BAZEL_VERSION="<版本号>"
# 优先使用内部定制版
DOWNLOAD_URL="<从上表选取链接>"
wget ${DOWNLOAD_URL} -O /tmp/bazel-${BAZEL_VERSION}
chmod +x /tmp/bazel-${BAZEL_VERSION}
sudo mv /tmp/bazel-${BAZEL_VERSION} /usr/local/bin/bazel-${BAZEL_VERSION}
sudo ln -sf /usr/local/bin/bazel-${BAZEL_VERSION} /usr/local/bin/bazel
bazel --version  # 验证
```

> **rules_go 版本要求**：Bazel 构建 Go 项目需要 `rules_go`。`rules_go` v0.31.0+ 支持 arm64 工具链，建议升级到 v0.39.1 或更高版本。详见阶段 5 案例库 VERSION-04。

---

## Blade

Blade 构建系统支持 Go 目标（`go_library` / `go_binary`）。Blade 2.0 起支持 arm64 架构和 Python3。

| 版本号 | 官方下载链接 | 内部定制版下载链接 |
|--------|-------------|-------------------|
| 3.0（最新） | `https://github.com/blade-build/blade-build/releases/latest` | <!-- 内部定制版链接待补充 --> |
| 2.0（最新） | `https://github.com/blade-build/blade-build/releases/tag/v2.0` | <!-- 内部定制版链接待补充 --> |

> **注意**：Blade 2.0 起支持 arm64 架构和 Python3。如果项目使用 2.0 之前的旧版 Blade，**优先升级到 2.0**（而非直接跳到 3.0），以减少版本跨度过大导致的兼容性问题。仅当 2.0 不满足项目需求时再升级到 3.0。Go 目标建议使用 Blade 3.0+ 以获得更好的 arm64 支持。

**安装方式：**

```bash
# 优先使用内部定制版
DOWNLOAD_URL="<从上表选取链接>"
wget ${DOWNLOAD_URL} -O /tmp/blade.zip
# 替换项目中的 blade zip 包
cp /tmp/blade.zip <项目中的blade zip包路径>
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
yum install make

# Ubuntu/Debian
apt-get install make

# 验证
make --version
```

---

## 链接选取规则

环境检测与安装流程按以下规则选取下载链接：

1. **优先使用内部定制版链接**：如果内部定制版链接已填写（非注释状态），使用内部定制版
2. **回退到官方链接**：如果内部定制版链接为空，使用官方下载链接
3. **链接不可用时的处理**：如果链接无法访问，记录错误并提示用户手动安装
