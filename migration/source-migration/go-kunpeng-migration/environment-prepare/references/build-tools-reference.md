# 构建工具下载与环境参考

阶段 1 由 `scripts/tool_installer.py` 按 [tool-sources.json](../assets/tool-sources.json) 自动下载、安装并登记；本页用于自动安装失败或手动补装。

链接顺序：内部定制版 > 国内镜像 > 官方。国内网络直连 `go.dev`、`proxy.golang.org` 或 `github.com` 常不可达，统一改用国内镜像或代理：
- Go tarball：首选 `https://mirrors.aliyun.com/golang/`，备选 `https://golang.google.cn/dl/`。
- GitHub Releases：在官方链接前加 `https://ghfast.top/` 或 `https://gh-proxy.com/`。
- `go mod download` / `go install`：设 `GOPROXY=https://goproxy.cn|https://mirrors.aliyun.com/goproxy/|https://goproxy.io|direct`、`GOSUMDB=sum.golang.google.cn` 与 `GOTOOLCHAIN=local`。

## 下载前先定版本、架构与校验

每一项下载都要先钉死版本与真实资产名、核对架构、校验并跑一次真实命令，细则与正反例见 [download-verification.md](download-verification.md)。

## Go 工具链（arm64）

Go 官方提供 `linux-arm64` 原生包，x86 主机另取 `linux-amd64` 包。`plan9-cfg` 提取器要求 `>= 1.23`，自动安装按 `go.mod` 定版本，手动补装沿用同一规则：

| `go.mod` 声明 | 安装版本 |
|---|---|
| `go 1.21`、`go 1.23.0`（低于默认版本） | 默认版本 `1.23.12` |
| `go 1.24` | `1.24.0`，须补全成三段，`go1.24` 没有对应的包 |
| `go 1.24.0` 与 `toolchain go1.24.5` | `1.24.5`，取两行中的较高者 |

```bash
GO_VERSION="1.23.12"   # 按上表替换
wget "https://mirrors.aliyun.com/golang/go${GO_VERSION}.linux-arm64.tar.gz" -O /tmp/go-${GO_VERSION}-arm64.tgz
# 校验和取 dl.google.com；golang.google.cn 的同名 .sha256 地址返回网页，不能用于校验
echo "$(curl -fsSL "https://dl.google.com/go/go${GO_VERSION}.linux-arm64.tar.gz.sha256")  /tmp/go-${GO_VERSION}-arm64.tgz" | sha256sum -c -
sudo mkdir -p /opt/kunpeng-migration/tools
sudo tar -C /tmp -xzf /tmp/go-${GO_VERSION}-arm64.tgz && sudo mv /tmp/go "/opt/kunpeng-migration/tools/go${GO_VERSION}"
# 登记到 manifest.json（register --key go 或 go-add），不要全局 export GOROOT
PATH="/opt/kunpeng-migration/tools/go${GO_VERSION}/bin:$PATH" go version
PATH="/opt/kunpeng-migration/tools/go${GO_VERSION}/bin:$PATH" go env GOOS GOARCH
file "/opt/kunpeng-migration/tools/go${GO_VERSION}/bin/go"     # 期望 ARM aarch64
```

多版本共存与交叉编译：
- 各版本解压到 `/opt/kunpeng-migration/tools/go<版本>` 并登记，切换时只改 `PATH`，不设全局 `GOROOT`。不用 `GOTOOLCHAIN=go<版本>` 自动切换，它会联网下载工具链，且与门禁固定的 `GOTOOLCHAIN=local` 不一致（见 [tool-registry.md](tool-registry.md) 与 [offline-dependencies.md](offline-dependencies.md)）。
- 交叉编译用 `GOARCH=amd64 go build`；含 CGO 且在 x86 主机交叉编译 arm64 时才需 `aarch64-linux-gnu-gcc`。

```bash
# CGO 交叉编译器：gcc-aarch64-linux-gnu 与 gcc-c++-aarch64-linux-gnu（Debian/Ubuntu 为 g++-aarch64-linux-gnu）
CGO_ENABLED=1 GOOS=linux GOARCH=arm64 CC=aarch64-linux-gnu-gcc CXX=aarch64-linux-gnu-g++ go build ./...
```

## Bazel / Blade / Make

| 工具 | 已核实可用的版本与资产 | 验证命令 |
|---|---|---|
| Bazel | `4.0.0`、`6.0.0` 有 `bazel-<ver>-linux-arm64` 与同名 `.sha256`；`0.24.1` **没有** arm64 资产，不要选。`rules_go` 需 `>= v0.31.0`（推荐 `v0.39.1+`） | `file bazel && bazel --version` |
| Blade | release 页面**没有资产**，PyPI 也无包，只能源码安装（2.0 起支持 arm64 与 Python3，Go 目标建议 3.0+） | `python3 -m blade --version` |
| Make | CentOS/RHEL `yum install make`；Ubuntu/Debian `apt-get install make` | `make --version` |

```bash
# Bazel：钉死版本，校验和随资产一起发布；装到 tools 下再建 /usr/local/bin 链接
BAZEL_VERSION="6.0.0"
sudo mkdir -p "/opt/kunpeng-migration/tools/bazel-${BAZEL_VERSION}"
wget "https://ghfast.top/https://github.com/bazelbuild/bazel/releases/download/${BAZEL_VERSION}/bazel-${BAZEL_VERSION}-linux-arm64" -O /tmp/bazel
wget "https://ghfast.top/https://github.com/bazelbuild/bazel/releases/download/${BAZEL_VERSION}/bazel-${BAZEL_VERSION}-linux-arm64.sha256" -O /tmp/bazel.sha256
(cd /tmp && sha256sum -c bazel.sha256)
file /tmp/bazel && chmod +x /tmp/bazel && sudo mv /tmp/bazel "/opt/kunpeng-migration/tools/bazel-${BAZEL_VERSION}/bazel"
sudo ln -sf "/opt/kunpeng-migration/tools/bazel-${BAZEL_VERSION}/bazel" /usr/local/bin/bazel && bazel --version

# Blade：源码安装（release 无资产），装完确认能在本机 import
git clone --depth=1 --branch <已确认的 tag> https://github.com/blade-build/blade-build.git /tmp/blade-build
sudo pip3 install /tmp/blade-build && python3 -m blade --version
```

`benchstat` 必须钉 commit（`golang/perf` 无 tag，`@latest` 不可复现）：`git ls-remote https://github.com/golang/perf HEAD` 取 commit，例如 `4febdb082b2ce2a0f9f6f496698aa5a2273279b8`，再 `go install golang.org/x/perf/cmd/benchstat@<commit>`，并把 commit 写进交付报告。

Blade 用 `git ls-remote --tags` 取 tag（已核实有 `v3.1.0`、`v3.0.1`、`v2.1.0`）。

## 系统 Clang 与 Sonic Native 可选工具链

| 工具 / 检查项 | 要求与说明 | 配置与检查 |
|---|---|---|
| 系统 Clang + objdump | 常规 Plan 9 迁移由 `c2plan9.py` 调用系统标准 Clang（`--target=aarch64-linux-gnu`）与 `objdump` 编译转换 | `clang --version && objdump --version` |
| `asm2arm_tool`（Sonic Native 可选） | 仅项目使用 Sonic Native 专有配置时安装，见 [native-loader-migration.md](../../source-migration-scan/references/native-loader-migration.md) | `asm2arm_build.py check-env --work-dir "$WORK_DIR"` |

已有安装可用 `tool_registry.py register` 登记 `clang`、`objdump`（或 Sonic Native 相关键），键的含义见 [tool-registry.md](tool-registry.md)。

## 链接选取规则

1. 优先内部定制版链接；为空时用国内镜像，再退官方链接。
2. 系统包管理器可直接安装的（Clang、binutils、make、git、file、GCC）优先走包管理器。
3. 链接不可访问时停止自动重试，记录原因写入 `tool_install_report.json` 与阶段 1 待确认项，并按 [offline-dependencies.md](offline-dependencies.md) 引导离线安装。

`tool_installer.py` 按同序选链，来源与资产见 [tool-sources.json](../assets/tool-sources.json)。
