# 构建工具下载与环境参考

安装工具时优先使用已提供的内部定制包。国内网络直连 `go.dev`、`proxy.golang.org` 或裸连 `github.com` 常不可达，禁止直连，统一改用官方中国镜像或国内代理：
- Go tarball：首选 `https://mirrors.aliyun.com/golang/`，备选 `https://golang.google.cn/dl/`。
- GitHub Releases：在官方链接前加 `https://ghfast.top/` 或 `https://gh-proxy.com/`（失效时切换）。
- `go mod download` / `go install`：显式指定 `GOPROXY=https://goproxy.cn,https://goproxy.io`。

## Go 工具链（arm64）

Go 官方提供 `linux-arm64` 原生包。常用参考版本（按需替换为项目所需版本）：
- `go1.21.5`: `https://mirrors.aliyun.com/golang/go1.21.5.linux-arm64.tar.gz`
- `go1.20.14`: `https://mirrors.aliyun.com/golang/go1.20.14.linux-arm64.tar.gz`
- `go1.19.10`: `https://mirrors.aliyun.com/golang/go1.19.10.linux-arm64.tar.gz`

```bash
GO_VERSION="<版本号>"
wget "https://mirrors.aliyun.com/golang/go${GO_VERSION}.linux-arm64.tar.gz" -O /tmp/go-${GO_VERSION}-arm64.tgz
sudo mkdir -p /opt/kunpeng-migration
sudo tar -C /tmp -xzf /tmp/go-${GO_VERSION}-arm64.tgz && sudo mv /tmp/go "/opt/kunpeng-migration/go${GO_VERSION}"
# 登记到 /opt/kunpeng-migration/manifest.json（register --key go 或 go-add），不要全局 export GOROOT
PATH="/opt/kunpeng-migration/go${GO_VERSION}/bin:$PATH" go version && go env GOOS GOARCH GOROOT GOPATH
```

多版本共存与交叉编译：
- 系统 Go >= 1.21 时可用 `GOTOOLCHAIN=go<版本>` 自动切换；`< 1.21` 或离线环境解压到 `/opt/kunpeng-migration/go<版本>` 并用 `tool_registry.py` 登记，切换时仅更新 `PATH`，不设置全局 `GOROOT`（详见 [tool-registry.md](tool-registry.md) 与 [offline-dependencies.md](offline-dependencies.md)）。
- Go 原生支持交叉编译（`GOARCH=amd64 go build`）；若含 CGO（`import "C"`）且在 x86 主机交叉编译 arm64，才需安装 `aarch64-linux-gnu-gcc`（鲲鹏原生编译用系统 `gcc`）。

```bash
# CGO 交叉编译器（CentOS/RHEL 用 yum install，Ubuntu/Debian 用 apt-get install）
# 包名：gcc-aarch64-linux-gnu 与 gcc-c++-aarch64-linux-gnu（Debian/Ubuntu 为 g++-aarch64-linux-gnu）
CGO_ENABLED=1 GOOS=linux GOARCH=arm64 CC=aarch64-linux-gnu-gcc CXX=aarch64-linux-gnu-g++ go build ./...
```

## Bazel / Blade / Make

| 工具 | 获取与版本要求 | 验证命令 |
|---|---|---|
| Bazel（`0.24.1` / `4.0.0` / `6.0.0`） | `https://github.com/bazelbuild/bazel/releases/download/<ver>/bazel-<ver>-linux-arm64`（可加代理前缀）；`rules_go` 需 `>= v0.31.0`（推荐 `v0.39.1+`） | `bazel --version` |
| Blade（`2.0` / `3.0`） | `https://github.com/blade-build/blade-build/releases`（2.0 起支持 arm64 与 Python3，旧版先升 2.0，Go 目标建议 3.0+） | `python3 -m blade --version` |
| Make | CentOS/RHEL `yum install make`；Ubuntu/Debian `apt-get install make` | `make --version` |

```bash
# Bazel 安装示例
BAZEL_VERSION="<版本号>"
wget "https://ghfast.top/https://github.com/bazelbuild/bazel/releases/download/${BAZEL_VERSION}/bazel-${BAZEL_VERSION}-linux-arm64" -O /tmp/bazel
chmod +x /tmp/bazel && sudo mv /tmp/bazel /usr/local/bin/bazel
```

## 定制 LLVM19 (`--go-frame`)、`asm2arm_tool` 与 SVE VL 检查

| 工具 / 检查项 | 要求与说明 | 配置与检查 |
|---|---|---|
| 定制 LLVM19 Clang | 须支持 `-mllvm=--go-frame`，普通发行版 LLVM 不可替代 | `clang --target=aarch64-linux-gnu -mllvm=--go-frame -S -x c - -o /dev/null` |
| `asm2arm_tool` + `link.ld` | 与 `CMake >= 3.16` 配合，由 `asm2arm_build.py setup --prefix /opt/kunpeng-migration` 每台机器构建一次并自动登记 | `asm2arm_build.py check-env --work-dir "$WORK_DIR"` |
| 机器 SVE VL (`--vl`) | 优先读 `prctl(PR_SVE_GET_VL)`，回退 `/proc/sys/abi/sve_default_vector_length` | 编译 SVE 候选必传 `--vl=<bytes>`（16/32/64），禁止写死 |

已有安装用 `tool_registry.py register` 登记 `custom_llvm_clang`、`asm2arm_tool` 与 `asm2arm_link_ld`，键的含义见 [tool-registry.md](tool-registry.md)。

## JDK 与 Ghidra Headless（可选，加速复杂 amd64 汇编反编译）

| 工具 | 要求与说明 | 配置与检查 |
|---|---|---|
| OpenJDK（17 / 21） | 支持 `linux/arm64` 与 `x86_64`；Ghidra 11.x 推荐 JDK 17 或 21 | `java -version` |
| Ghidra (`analyzeHeadless`) | 解压官方发行包（Java 实现支持跨架构运行在鲲鹏 ARM64，仅首次分析需本地临时工程目录） | `GHIDRA_INSTALL_DIR/support/analyzeHeadless` |

用 `tool_registry.py register --key java` 与 `--key ghidra_headless` 登记 JDK 与 Ghidra 目录，`preflight_scan.py` 与 `amd64_ghidra_decompile.py` 自动发现。未安装时流程自动降级为基于 `*_briefs.md` 的分析，不阻断迁移。

## 天秤源码优化工具（可选，C 种子向量化建议）

| 工具 | 要求与说明 | 配置与检查 |
|---|---|---|
| `tiancheng` | 独立压缩包 `tiancheng-x.x.x-Linux-Kunpeng.tar.gz`，解压后在工具目录运行；自带 Clang，与定制 LLVM19 相互独立 | `tiancheng_vectorize.py check-env --work-dir "$WORK_DIR"` |

在 `/opt/kunpeng-migration/manifest.json` 中登记 `"tiancheng"`（可执行文件或安装目录）或设置环境变量 `TIANCHENG_BIN` 供 `preflight_scan.py` 与 `tiancheng_vectorize.py` 自动发现。未安装时阶段 4 自动跳过，改由模型手写向量化 C，不阻断迁移。

## 链接选取规则

1. 若当前环境或用户提供了内部定制版工具链，优先使用内部定制版。
2. 未提供内部定制版时，按上表使用官方或国内镜像链接。
3. 下载失败或无网络时停止自动重试，记录原因并按 [offline-dependencies.md](offline-dependencies.md) 引导离线安装。
