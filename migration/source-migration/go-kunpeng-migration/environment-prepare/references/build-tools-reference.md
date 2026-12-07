# 构建工具下载与环境参考

安装工具时优先使用已提供的内部定制包。国内网络直连 `go.dev`、`proxy.golang.org` 或裸连 `github.com` 常不可达，禁止直连，统一改用官方中国镜像或国内代理：
- Go tarball：首选 `https://mirrors.aliyun.com/golang/`，备选 `https://golang.google.cn/dl/`。
- GitHub Releases：在官方链接前加 `https://ghfast.top/` 或 `https://gh-proxy.com/`（失效时切换）。
- `go mod download` / `go install`：显式指定 `GOPROXY=https://goproxy.cn,https://goproxy.io`。

## 下载前先定版本、架构与校验

每一项下载都要先钉死版本与真实资产名、核对架构、校验并跑一次真实命令，细则与正反例见 [download-verification.md](download-verification.md)。

## Go 工具链（arm64）

Go 官方提供 `linux-arm64` 原生包。`plan9-cfg` 提取器要求 `>= 1.23`，`go2c` 要求 `>= 1.21`，项目自身版本以 `go.mod` 为准：

- `go1.23.12`（提取器与多数项目通用）：`https://mirrors.aliyun.com/golang/go1.23.12.linux-arm64.tar.gz`
- `go1.21.5`（`go2c` 下限）：`https://mirrors.aliyun.com/golang/go1.21.5.linux-arm64.tar.gz`
- x86 主机另取 `linux-amd64` 包

```bash
GO_VERSION="1.23.12"
wget "https://mirrors.aliyun.com/golang/go${GO_VERSION}.linux-arm64.tar.gz" -O /tmp/go-${GO_VERSION}-arm64.tgz
sudo mkdir -p /opt/kunpeng-migration
sudo tar -C /tmp -xzf /tmp/go-${GO_VERSION}-arm64.tgz && sudo mv /tmp/go "/opt/kunpeng-migration/go${GO_VERSION}"
# 登记到 manifest.json（register --key go 或 go-add），不要全局 export GOROOT
PATH="/opt/kunpeng-migration/go${GO_VERSION}/bin:$PATH" go version
PATH="/opt/kunpeng-migration/go${GO_VERSION}/bin:$PATH" go env GOOS GOARCH
file "/opt/kunpeng-migration/go${GO_VERSION}/bin/go"     # 期望 ARM aarch64
```

多版本共存与交叉编译：
- 系统 Go >= 1.21 可用 `GOTOOLCHAIN=go<版本>` 自动切换；`< 1.21` 或离线环境解压到 `/opt/kunpeng-migration/go<版本>` 并登记，切换时只改 `PATH`，不设全局 `GOROOT`（见 [tool-registry.md](tool-registry.md) 与 [offline-dependencies.md](offline-dependencies.md)）。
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
# Bazel：钉死版本，校验和随资产一起发布
BAZEL_VERSION="6.0.0"
wget "https://ghfast.top/https://github.com/bazelbuild/bazel/releases/download/${BAZEL_VERSION}/bazel-${BAZEL_VERSION}-linux-arm64" -O /tmp/bazel
wget "https://ghfast.top/https://github.com/bazelbuild/bazel/releases/download/${BAZEL_VERSION}/bazel-${BAZEL_VERSION}-linux-arm64.sha256" -O /tmp/bazel.sha256
(cd /tmp && sha256sum -c bazel.sha256)
file /tmp/bazel && chmod +x /tmp/bazel && sudo mv /tmp/bazel /usr/local/bin/bazel && bazel --version

# Blade：源码安装（release 无资产），装完确认能在本机 import
git clone --depth=1 --branch <已确认的 tag> https://github.com/blade-build/blade-build.git /tmp/blade-build
sudo pip3 install /tmp/blade-build && python3 -m blade --version
```

`benchstat` 必须钉 commit（`golang/perf` 无 tag，`@latest` 不可复现）：`git ls-remote https://github.com/golang/perf HEAD` 取 commit，例如 `4febdb082b2ce2a0f9f6f496698aa5a2273279b8`，再 `go install golang.org/x/perf/cmd/benchstat@<commit>`，并把 commit 写进交付报告。Blade 用 `git ls-remote --tags` 取 tag（已核实有 `v3.1.0`、`v3.0.1`、`v2.1.0`）。

## 定制 LLVM19 (`--go-frame`)、`asm2arm_tool` 与 SVE VL 检查

| 工具 / 检查项 | 要求与说明 | 配置与检查 |
|---|---|---|
| 定制 LLVM19 Clang | 须支持 `-mllvm=--go-frame`，普通发行版 LLVM 不可替代 | `clang --target=aarch64-linux-gnu -mllvm=--go-frame -S -x c - -o /dev/null` |
| `asm2arm_tool` + `link.ld` | 与 `CMake >= 3.16` 配合，由 `asm2arm_build.py setup --prefix /opt/kunpeng-migration` 每台机器构建一次并自动登记 | `asm2arm_build.py check-env --work-dir "$WORK_DIR"` |
| 机器 SVE VL (`--vl`) | 优先读 `prctl(PR_SVE_GET_VL)`，回退 `/proc/sys/abi/sve_default_vector_length` | 编译 SVE 候选必传 `--vl=<bytes>`（16/32/64），禁止写死 |

已有安装用 `tool_registry.py register` 登记 `custom_llvm_clang`、`asm2arm_tool` 与 `asm2arm_link_ld`，键的含义见 [tool-registry.md](tool-registry.md)。`asm2arm_build.py setup` 按分支 `--depth=1` 克隆，源码会随分支移动；构建后它把实际 commit 写进登记表 `custom_llvm_commit` 与 `asm2arm_commit`，复现或排查问题以这两个 commit 为准。

## JDK、Ghidra、天秤与定制 LLVM19

存在可迁移 `.s` 且反编译链路或 `tiancheng` 未就绪时，阶段 1 生成 `env_ghidra` / `env_tiancheng`，阶段 3 询问安装登记、提供路径还是确认跳过。JDK 与 Ghidra 的版本、资产、SHA-256 与 ARM64 限制见 [ghidra-jdk-install.md](ghidra-jdk-install.md)；天秤与定制 LLVM19 无公开下载地址，见 [internal-tools-install.md](internal-tools-install.md)。确认跳过后阶段 4 基于 `*_briefs.md` 手写 C。

## 链接选取规则

内部定制版优先；否则用上表的官方或国内镜像。下载失败或无网络时停止自动重试，记录原因并按 [offline-dependencies.md](offline-dependencies.md) 引导离线安装。
