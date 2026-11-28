# 项目特有案例库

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

> **硬性约束**：遇到代码仓无权限访问时，**严禁在服务器其他目录查找相关代码仓**，**必须**向用户提问，由用户提供已下载好的代码仓本地路径。

1. 向用户提问获取已下载的代码仓本地路径
2. 使用 go.mod 的 replace 指令指向本地路径：

```
// go.mod
replace github.com/myorg/private-lib => /data/projects/private-lib
```

3. 或配置 GOPRIVATE 环境变量（如果有权限配置）：

```bash
go env -w GOPRIVATE=github.com/myorg/*
# 配置 SSH 或 HTTPS 凭据后
go mod download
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

1. 确认 Blade 版本支持 arm64（Blade 2.0 起支持，Go 目标建议 >= 3.0）：
```bash
blade --version
```

2. 如果版本过旧，升级 Blade（参考 build-tools-reference.md）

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

```bash
blade build //app:app
file app  # 确认产物架构为 aarch64
```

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
  image: golang:1.21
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
  image: golang:1.21
  script:
    - CGO_ENABLED=0 GOOS=linux GOARCH=arm64 go build -o bin/app-arm64 ./cmd/app
```

3. 如果使用 CGO，需要安装交叉编译器：
```yaml
build-cross-cgo:
  stage: build
  image: golang:1.21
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
# 旧：仅 amd64
# FROM golang:1.21 as builder

# 新：多架构支持
FROM --platform=$BUILDPLATFORM golang:1.21 as builder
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

2. 使用 `docker buildx` 构建多架构镜像：
```bash
docker buildx build --platform linux/amd64,linux/arm64 -t myapp:latest .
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

1. 确认动态库已安装且为 arm64 架构：
```bash
find / -name "libxxx.so*" 2>/dev/null
file /usr/lib/libxxx.so
```

2. 如果未安装，安装 ARM 版本：
```bash
yum install libxxx  # CentOS
apt-get install libxxx  # Ubuntu
```

3. 如果库在非标准路径，配置动态库搜索路径：
```bash
# 临时
export LD_LIBRARY_PATH=/usr/local/lib:$LD_LIBRARY_PATH

# 永久
echo "/usr/local/lib" | sudo tee /etc/ld.so.conf.d/local.conf
sudo ldconfig
```

4. 或在编译时使用静态链接：
```bash
# 静态链接 CGO
CGO_ENABLED=1 go build -ldflags '-extldflags "-static"' -o app ./cmd/app
```

### 验证方式

```bash
# 确认动态库依赖
ldd app
# 所有库应显示路径且架构为 aarch64
```

---

## PROJECT-06：Makefile 中硬编码了 x86 编译目标

### 错误现象

Makefile 执行时始终编译 amd64 产物，无法生成 arm64。

### 根因

Makefile 中硬编码了 `GOARCH=amd64` 或使用了固定 amd64 的编译命令。

### 修复方法

1. 修改 Makefile 支持多架构：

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

```bash
make build-arm64
file bin/app-arm64
# 期望：ELF 64-bit LSB executable, ARM aarch64
```
