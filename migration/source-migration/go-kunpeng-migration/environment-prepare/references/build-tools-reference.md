# 构建工具下载与环境参考

环境安装时优先使用内部定制包（若已提供），否则使用官方或国内镜像链接，并显式设置国内代理。国内网络直连 `go.dev`、`proxy.golang.org` 或裸连 `github.com` 通常不可达或极慢，迁移中禁止直连，统一改用国内镜像与代理：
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
sudo rm -rf /usr/local/go && sudo tar -C /usr/local -xzf /tmp/go-${GO_VERSION}-arm64.tgz
export GOROOT=/usr/local/go GOPATH=$HOME/go PATH=$GOROOT/bin:$GOPATH/bin:$PATH
go version && go env GOOS GOARCH GOROOT GOPATH
```

多版本共存与交叉编译：
- 系统 Go >= 1.21 时优先用 `GOTOOLCHAIN=go<版本>` 自动切换；`< 1.21` 或离线环境解压多个 `/opt/go-<版本>` 并切 `GOROOT`/`PATH`（见 [offline-dependencies.md](../../references/offline-dependencies.md)）。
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

## 链接选取规则

1. 若当前环境或用户提供了内部定制版工具链，优先使用内部定制版。
2. 未提供内部定制版时，按上表使用官方或国内镜像链接。
3. 下载失败或无网络时停止自动重试，记录原因并按 [offline-dependencies.md](../../references/offline-dependencies.md) 引导离线安装。
