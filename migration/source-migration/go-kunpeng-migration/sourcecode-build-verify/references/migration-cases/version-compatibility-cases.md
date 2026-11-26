# 版本兼容性案例库

> 本文件是版本兼容性案例的详细修复方法。通过 [version-compatibility-index.md](version-compatibility-index.md) 路由定位案例 ID 后，按 ID 查看完整修复方法。

---

## VERSION-01：Go 版本过低不支持 arm64 特性

### 错误现象

```
go: go.mod requires go >= 1.21
```
或
```
src/main.go:10:2: undefined: min
src/main.go:15:2: undefined: max
```

### 根因

项目 go.mod 中声明了较高的 Go 版本（如 `go 1.21`），但鲲鹏环境安装的 Go 版本过低（如 `go 1.19`），缺少新版本引入的内置函数或语言特性。

### 修复方法

**方案一：升级 Go 版本（推荐）**

```bash
# 下载对应版本的 Go（arm64；go.dev 直连国内不可达，用阿里云镜像）
GO_VERSION=1.21.5
wget https://mirrors.aliyun.com/golang/go${GO_VERSION}.linux-arm64.tar.gz

# 安装
sudo rm -rf /usr/local/go
sudo tar -C /usr/local -xzf go${GO_VERSION}.linux-arm64.tar.gz

# 验证
go version
# 期望输出：go version go1.21.5 linux/arm64
```

**方案二：降级项目 Go 版本要求**

如果无法升级 Go，修改 go.mod 中的 go 指令（需确保代码不使用新版本特性）：

```
// go.mod
go 1.19  // 从 1.21 降级
```

> **注意**：降级后需检查代码是否使用了高版本特性（如泛型、min/max 内置函数等），如有则需改写。

### 验证方式

```bash
go version  # 确认版本
go build ./...
```

---

## VERSION-02：CGO 依赖的 C 库版本与 ARM 环境不匹配

### 错误现象

```
undefined reference to `xxx_function'
```
或
```
/version/libxxx.so: undefined symbol: xxx_function
```

### 根因

CGO 依赖的 C 库版本与项目编译时预期版本不一致。ARM 环境安装的 C 库版本过旧，缺少项目需要的符号；或从源码编译的 ARM 版本与 x86 版本 API 不一致。

### 修复方法

1. 确认项目所需的 C 库版本：
```bash
# 检查 CGO 代码中引用的库版本
grep -rn '#cgo.*LDFLAGS' --include="*.go" $PROJECT_ROOT
```

2. 安装匹配版本的 C 库：
```bash
# 从源码编译指定版本
cd $WORK_DIR/downloads
git clone https://github.com/xxx/libxxx.git
cd libxxx
git checkout <所需版本tag>
mkdir build && cd build
cmake .. -DCMAKE_INSTALL_PREFIX=/usr/local
make -j$(nproc) && sudo make install
```

3. 确认 CGO LDFLAGS 指向正确路径：
```go
// #cgo LDFLAGS: -L/usr/local/lib -lxxx
```

### 验证方式

```bash
# 确认库已安装且架构正确
file /usr/local/lib/libxxx.so
# 期望：ELF 64-bit LSB shared object, ARM aarch64

# 确认符号存在
nm -D /usr/local/lib/libxxx.so | grep xxx_function
```

---

## VERSION-03：Go 模块依赖版本在 arm64 上有已知 bug

### 错误现象

```
panic: runtime error: invalid memory address
github.com/xxx/yyy.funcName(...)
```

### 根因

某些 Go 模块依赖在特定版本上存在 arm64 平台的已知 bug（如 unsafe 操作、汇编实现不正确等）。

### 修复方法

1. 查询依赖的 issue tracker 是否有 arm64 相关 bug
2. 升级到已修复版本：
```bash
go get github.com/xxx/yyy@latest
go mod tidy
```
3. 如果上游未修复，fork 并修复后用 replace 指向 fork 版本：
```
// go.mod
replace github.com/xxx/yyy => github.com/myfork/yyy v1.0.1-arm64fix
```

### 验证方式

```bash
# 运行测试
GOOS=linux GOARCH=arm64 go test ./...
```

---

## VERSION-04：Bazel rules_go 版本过旧不支持 arm64

### 错误现象

```
no such target '@io_bazel_rules_go//go/toolchain:linux_arm64'
```

### 根因

Bazel 项目使用的 rules_go 版本过旧，不支持 arm64 平台工具链。

### 修复方法

升级 WORKSPACE/MODULE.bazel 中的 rules_go 版本：

```python
# WORKSPACE 或 MODULE.bazel
# 旧版本
# go_rules_version = "v0.29.0"

# 升级到支持 arm64 的版本
# 国内网络注意：mirror.bazel.build 与 github.com 直连不可达时，
# 在 urls 前加代理前缀 https://ghfast.top/ 或 https://gh-proxy.com/（见 build-tools-reference.md 镜像约定）
go_rules_version = "v0.39.1"
http_archive(
    name = "io_bazel_rules_go",
    sha256 = "<新版本 sha256>",
    urls = [
        "https://mirror.bazel.build/github.com/bazelbuild/rules_go/releases/download/{}/rules_go-{}.zip".format(go_rules_version, go_rules_version),
        "https://github.com/bazelbuild/rules_go/releases/download/{}/rules_go-{}.zip".format(go_rules_version, go_rules_version),
    ],
)
```

确保 .bazelrc 中有 arm64 配置：

```bash
# .bazelrc
build:linux_arm64 --platforms=@io_bazel_rules_go//go/toolchain:linux_arm64
```

### 验证方式

```bash
bazel build //... --config=linux_arm64 --verbose_failures
```

---

## VERSION-05：Go 模块 replace 指向的本地路径在 ARM 上不存在

### 错误现象

```
go: replacing github.com/xxx/yyy: directory /path/to/local does not exist
```

### 根因

go.mod 中的 replace 指令指向 x86 开发环境的本地路径，该路径在 ARM 服务器上不存在。

### 修复方法

1. 将本地依赖同步到 ARM 服务器
2. 修改 replace 指令指向 ARM 上的实际路径：
```
// go.mod
replace github.com/xxx/yyy => /data/projects/yyy  // ARM 上的路径
```
3. 或改为远程仓库引用：
```
// go.mod
replace github.com/xxx/yyy => github.com/myorg/yyy v1.0.1-arm64
```

### 验证方式

```bash
go mod verify
go build ./...
```

---

## VERSION-06：CGO 编译器版本不兼容导致链接失败

### 错误现象

```
ld.lld: error: incompatible object file
```
或
```
/usr/bin/ld: cannot use 'xxx.o' with output
```

### 根因

CGO 编译时使用的 C 编译器版本与 Go 工具链不兼容，或交叉编译时混合了 x86 和 arm64 的目标文件。

### 修复方法

1. 确保使用正确的 C 编译器：
```bash
# ARM 原生编译
CC=gcc CGO_ENABLED=1 go build ./...

# 交叉编译
CC=aarch64-linux-gnu-gcc CGO_ENABLED=1 GOOS=linux GOARCH=arm64 go build ./...
```

2. 清理旧的编译缓存：
```bash
go clean -cache
go clean -modcache  # 谨慎，会删除所有模块缓存
```

3. 确保不混合 x86 和 arm64 的目标文件：
```bash
# 检查 vendor 中的 .o/.a 文件架构
find vendor -name "*.o" -o -name "*.a" | xargs file
```

### 验证方式

```bash
go build ./...
file bin/app  # 确认产物架构
```
