# 项目构建与环境案例库

> 索引入口：[project-specific-index.md](project-specific-index.md)（按索引行号分段读取）。文件名里的 `project-specific` 是历史命名，内容是通用的构建系统与运行环境问题，不含任何具体项目的私有信息。
> 统一验证方式：修完按 [sourcecode-build-verify/SKILL.md](../../SKILL.md) 第 1 节跑 1 次 `go_verify_gate.py pkg --stage quick`，并记一条 `state_manager.py fix`。各案例不再重复这段。

## PROJECT-01：私有 Go 模块仓库无权限访问

### 错误现象

```
go: downloading example.com/priv v1.2.3
go: example.com/priv@v1.2.3: Permission denied (publickey).
go: example.com/priv@v1.2.3: could not read Username: terminal prompts disabled
```

### 根因

项目依赖私有 Go 模块仓库，ARM 环境上没有配置 SSH 密钥或 HTTPS 凭据。

### 修复方法

硬约束：遇到代码仓无权限访问时，严禁在服务器其他目录查找相关代码仓，必须向用户提问，由用户提供已下载好的代码仓本地路径。

拿到本地路径后按 [kunpeng-confirmed-write.md](../../../dependency-analysis/references/kunpeng-confirmed-write.md) 的 `state_manager.py switch` 流程切换，`--kind path` 指向该路径：先 `--action plan` 备份受影响文件，逐项向用户确认后执行，再 `record` 与 `verify`。不要直接改 `go.mod`。

不通过 `go env -w GOPRIVATE` 加直连拉取：阶段 2 只读、不下载依赖，且国内网络直连私有仓与公共代理都不可达。

## PROJECT-02：Blade 构建系统 Go 目标在 arm64 上编译失败

### 错误现象

```
blade: error: go_binary target 'app' build failed
```

### 根因

Blade 版本过旧不支持 arm64，或 BUILD 文件里的 Go 目标配置缺 arm64 支持。

### 修复方法

1. 确认 Blade 版本：2.0 起支持 arm64，Go 目标建议 3.0+。版本过旧时按 [build-tools-reference.md](../../../environment-prepare/references/build-tools-reference.md) 的 Blade 段源码安装。
2. 检查 BUILD 文件的 Go 目标配置：

```python
go_binary(
    name = 'app',
    srcs = ['main.go'],
    deps = [
        '//pkg:lib',
    ],
)
```

3. 确认 ARM 上 Go 工具链可用：`go version`。

### 验证方式

```bash
blade build app
file app   # 期望 ELF 64-bit LSB executable, ARM aarch64
```

## PROJECT-05：Go 程序运行时找不到 ARM 版动态库

### 错误现象

```
./app: error while loading shared libraries: libxxx.so: cannot open shared object file: No such file or directory
```

### 根因

CGO 程序在 ARM 上运行时，链接的 C 动态库未安装，或不在动态库搜索路径里。

### 修复方法

1. 确认库已安装且是 arm64：`find / -name "libxxx.so*" 2>/dev/null` 后按 GENERIC-07 的架构判据 `file` 核对。
2. 库未安装时按阶段 3 的决策补装，系统级安装（包管理器、`/etc/ld.so.conf.d` + `ldconfig`）写进交付报告的「必须执行」项由用户执行，不在任务内 `sudo` 改系统目录。
3. 库在非标准路径时优先用链接期 rpath 固定：`go build -ldflags '-extldflags "-Wl,-rpath,<库目录>"'`。`LD_LIBRARY_PATH` 只用于临时排查。
4. 静态链接是可选项，但会改变部署形态，需向用户确认后再用：`CGO_ENABLED=1 go build -ldflags '-extldflags "-static"' -o app ./cmd/app`。

### 验证方式

```bash
ldd app   # 所有库都应解析出路径且架构为 aarch64
```

## PROJECT-06：Makefile 中硬编码了 x86 编译目标

### 错误现象

Makefile 执行时始终编译 amd64 产物，无法生成 arm64。

### 根因

Makefile 里硬编码了 `GOARCH=amd64`，或用了固定 amd64 的编译命令。

### 修复方法

1. 改成按主机架构推导，并保留显式的 arm64 目标：

```makefile
ARCH ?= $(shell uname -m)
GOARCH := $(shell echo $(ARCH) | sed 's/x86_64/amd64/' | sed 's/aarch64/arm64/')

build:
	CGO_ENABLED=1 GOOS=linux GOARCH=$(GOARCH) go build -o bin/app ./cmd/app

build-arm64:
	CGO_ENABLED=1 GOOS=linux GOARCH=arm64 go build -o bin/app-arm64 ./cmd/app
```

2. 交叉编译时的 `CC` 与 `CXX` 按 [build-tools-reference.md](../../../environment-prepare/references/build-tools-reference.md) 的「Go 工具链（arm64）」设置，不要在 Makefile 里另写一套。

### 验证方式

```bash
make build-arm64
file bin/app-arm64   # 期望 ELF 64-bit LSB executable, ARM aarch64
```
