# 项目特有案例库

> 构建镜像、CI、Bazel/Blade SDK 均沿用项目实际 Go 版本与发行方；工具配置变更不得隐式升降级 Go。依赖和环境变更按[无人值守执行规则](../../../SKILL.md#35-无人值守执行)处理。下方 `go` 命令均指项目锁定工具链，执行时使用其绝对路径并禁用自动切换。

> 本文件是项目特有案例的详细修复方法。通过 [project-specific-index.md](project-specific-index.md) 路由定位案例 ID 后，按 ID 查看完整修复方法。

---

## PROJECT-01：私有 Go 模块仓库无权限访问

### 错误现象

```
go: downloading github.com/myorg/private-lib v1.2.3
go: github.com/myorg/private-lib@v1.2.3: Permission denied (publickey).
```
或
```
go: github.com/myorg/private-lib@v1.2.3: could not read Username: terminal prompts disabled
```

### 根因

项目依赖私有 Go 模块仓库，ARM 环境上未配置 SSH 密钥或 HTTPS 凭据，无法拉取私有模块。

### 修复方法

> **硬性约束**：遇到代码仓无权限访问时，**严禁在服务器其他目录查找相关代码仓**，仅使用已有授权且明确的路径或获取方式。

1. 优先复用已确认的代码仓路径。没有授权的可用路径或获取方式时，记录访问缺口及受影响目标，转向独立目标
2. 将授权路径中的依赖复制到实际验证主机的 `WORK_DIR`。按[本地依赖验证流程](../../SKILL.md#213-复用已授权本地路径)在临时验证副本中使用 `replace`，让构建指向依赖副本。

3. 如果问题涉及私有模块的代理或校验策略，按项目已有设置和失败模块的实际模块路径确定所需前缀，合并原有模式得到 `PRIVATE_MODULE_PATTERNS`。若缺少授权或仓库凭据，沿用前述访问缺口处理。

```bash
# 仅在已有授权且凭据已就绪时，限定当前命令环境
GOPRIVATE="${PRIVATE_MODULE_PATTERNS:?}" GOTOOLCHAIN=local "$PROJECT_GO" mod download
```

### 验证方式

```bash
go mod verify
go build ./...
```

---

## PROJECT-02：Blade 构建系统 Go 目标在 arm64 上编译失败

### 错误现象

```
blade: error: go_binary target 'app' build failed
```

### 根因

Blade 构建系统的版本过旧不支持 arm64，或 BUILD 文件中的 Go 目标配置缺少 arm64 支持。

### 修复方法

1. 确认 Blade 版本 >= 3.0：
```bash
blade --version
```

2. 若配置仍不能满足要求，在已有准备授权范围内选择兼容项目 Go 的 Blade 版本。缺少授权时记录受影响目标及所需版本（参考 build-tools-reference.md）

3. 检查 BUILD 文件中的 Go 目标配置：
```python
# BUILD 文件
go_binary(
    name = 'app',
    srcs = ['main.go'],
    deps = [
        '//pkg:lib',
    ],
)
# Blade 3.0+ 自动支持 arm64，通常无需额外配置
```

4. 确保 Go 工具链在 ARM 上可用：
```bash
go version  # 确认 arm64 Go
```

### 验证方式

按阶段 5 记录的 Blade 命令、目标和构建配置复跑，再用 `file` 检查该目标实际输出的产物架构。

---

## PROJECT-03：CI/CD 流水线缺少 arm64 构建节点

### 错误现象

项目在 CI/CD 流水线中无法构建 arm64 产物。

### 根因

CI/CD 流水线仅配置了 x86 构建节点，缺少 arm64 构建节点或交叉编译配置。

### 修复方法

1. 在 CI/CD 配置中添加 arm64 构建步骤：

**GitLab CI 示例**：
```yaml
build-arm64:
  stage: build
  image: <项目同版本同发行方Go构建镜像>
  variables:
    GOOS: linux
    GOARCH: arm64
    CGO_ENABLED: "0"
  script:
    - go build -o bin/app-arm64 ./cmd/app
  artifacts:
    paths:
      - bin/app-arm64
```

2. 或使用交叉编译（无需 arm64 节点）：
```yaml
build-cross:
  stage: build
  image: <项目同版本同发行方Go构建镜像>
  script:
    - CGO_ENABLED=0 GOOS=linux GOARCH=arm64 go build -o bin/app-arm64 ./cmd/app
```

3. 如果使用 CGO，需要安装交叉编译器：
```yaml
build-cross-cgo:
  stage: build
  image: <项目同版本同发行方Go构建镜像>
  before_script:
    - apt-get update && apt-get install -y gcc-aarch64-linux-gnu
  script:
    - CGO_ENABLED=1 GOOS=linux GOARCH=arm64 CC=aarch64-linux-gnu-gcc go build -o bin/app-arm64 ./cmd/app
```

---

## PROJECT-04：Docker 构建缺少 arm64 基础镜像

### 错误现象

```
no matching manifest for linux/amd64 in the manifest list entries
```

### 根因

Docker 构建时使用了仅支持 amd64 的基础镜像，缺少 arm64 支持。

### 修复方法

1. 使用多架构基础镜像：
```dockerfile
# 示例须替换为项目实际版本；不能因迁移更新容器 Go
# 旧：仅 amd64
# FROM <项目同版本同发行方Go构建镜像> as builder

# 新：多架构支持
FROM --platform=$BUILDPLATFORM <项目同版本同发行方Go构建镜像> as builder
ARG TARGETPLATFORM
ARG BUILDPLATFORM
RUN echo "Building on $BUILDPLATFORM for $TARGETPLATFORM"

COPY . /src
WORKDIR /src
RUN CGO_ENABLED=0 go build -o /app ./cmd/app

FROM --platform=$TARGETPLATFORM alpine:latest
COPY --from=builder /app /app
ENTRYPOINT ["/app"]
```

2. 使用项目实际的镜像标签、Dockerfile 和构建上下文执行多架构构建，保留项目所需的其余构建参数。例如：
```bash
docker buildx build --platform linux/amd64,linux/arm64 -t "${PROJECT_IMAGE_TAG:?}" -f "${PROJECT_DOCKERFILE:?}" "${PROJECT_BUILD_CONTEXT:?}"
```

---

## PROJECT-05：Go 程序运行时找不到 ARM 版动态库

### 错误现象

```
./app: error while loading shared libraries: libxxx.so: cannot open shared object file: No such file or directory
```

### 根因

CGO 程序在 ARM 上运行时，链接的 C 动态库未安装或不在动态库搜索路径中。

### 修复方法

1. 从当前产物的加载错误或动态依赖表取缺失的库名，按该目标的链接参数、运行时搜索路径和发行版包记录定位候选文件，用 `file` 核对其架构。
2. 需要准备库时，按实际发行版和目标 ABI 选择提供该库的包。库已存在时，沿用项目加载方式，在验证进程中加入实际库目录并复跑该入口。
3. 若项目支持静态链接且能提供兼容的静态库，在原构建目标上应用其静态链接参数，保留实际包路径、构建标签和产物位置。

### 验证方式

在目标机检查本次构建产物的依赖解析，确认所需库的路径和架构，并通过原入口复跑先前失败的调用。

---

## PROJECT-06：Makefile 中硬编码了 x86 编译目标

### 错误现象

Makefile 执行时始终编译 amd64 产物，无法生成 arm64。

### 根因

Makefile 中硬编码了 `GOARCH=amd64` 或使用了固定 amd64 的编译命令。

### 修复方法

1. 修改原项目的构建目标以支持多架构。以下 Makefile 示例中的目标、包路径和产物路径须按当前项目原构建规则填写。

```makefile
# 旧：硬编码 amd64
# build:
#     CGO_ENABLED=1 GOARCH=amd64 go build -o bin/app ./cmd/app

# 新：支持多架构
ARCH ?= $(shell uname -m)
GOARCH := $(shell echo $(ARCH) | sed 's/x86_64/amd64/' | sed 's/aarch64/arm64/')

build:
	CGO_ENABLED=1 GOOS=linux GOARCH=$(GOARCH) go build -o bin/app ./cmd/app

build-arm64:
	CGO_ENABLED=1 GOOS=linux GOARCH=arm64 go build -o bin/app-arm64 ./cmd/app

build-amd64:
	CGO_ENABLED=1 GOOS=linux GOARCH=amd64 go build -o bin/app-amd64 ./cmd/app
```

2. 确保交叉编译时设置正确的 C 编译器：

```makefile
build-arm64-cgo:
	CGO_ENABLED=1 GOOS=linux GOARCH=arm64 CC=aarch64-linux-gnu-gcc go build -o bin/app-arm64 ./cmd/app
```

### 验证方式

使用该项目实际的 arm64 Make 目标重新构建，对生成的二进制执行 `file` 并核对目标架构。
