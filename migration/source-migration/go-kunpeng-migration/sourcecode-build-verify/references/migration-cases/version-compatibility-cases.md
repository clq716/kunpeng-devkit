# 版本兼容性案例库

> 本文件是版本兼容性案例的详细修复方法。通过 [version-compatibility-index.md](version-compatibility-index.md) 路由定位案例 ID 后，按 ID 查看完整修复方法。文中既有授权包括阶段 3 直接决定或真实统一委托，后续选项按[无人值守规则](../../../SKILL.md#35-无人值守执行)自动选择、记录并执行；没有逐项确认不等于缺授权。

---

## VERSION-01：项目 Go 工具链或依赖要求不匹配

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

实际调用了错误的 Go 工具链，或新引入代码/依赖要求超过项目已锁定版本。错误不证明 arm64 迁移必须升级 Go；项目声明 Go 1.16 时仍保留该语言版本和依赖约束。

### 修复方法

1. 对照阶段 1 的 `PROJECT_GO`、完整版本/发行方和原始 `go`/`toolchain` 声明，检查 shell、Make/Bazel/Blade/容器实际选择的工具链。恢复阶段 1 选定的实际 SDK，使用 `GOTOOLCHAIN=local` 防止自动切换。
2. 已锁定的 SDK 失效时，按[本机 Go 选择规则](../../../references/go-version-capabilities.md)重新查找声明版本和更高兼容版本；换用 SDK 后更新相关构建与验证证据。如果本机均不满足，仅在已有明确 Go 下载同意时下载，否则记录缺口。
3. 新代码使用过高版本 API/语法，或候选依赖/CPU 检测包/Loader 要求过高时，选兼容实现或固定兼容依赖版本。模板输出也必须符合项目版本；不能用浮动最新版依赖、升级 Go 或只降低 `go.mod` 字段掩盖不兼容。
4. 无兼容方案时按[无人值守执行规则](../../../SKILL.md#35-无人值守执行)保留失败证据和未完成项，继续独立目标。禁用功能须有既有授权，回退的性能与功能限制如实报告。Sonic Native 仍只按专用生成和黑盒验证流程处理。

### 验证方式

使用项目实际工具链重新构建与执行适用测试，确认版本/发行方及 `go`/`toolchain` 声明未变。只验证本项目要求的版本范围；不强制安装 Go 1.20–1.26 矩阵。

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
2. 若已有修复，在既有依赖变更授权范围内选择兼容项目 Go 的固定版本并执行。缺少授权时记录候选和受影响项。
```bash
GOTOOLCHAIN=local "$PROJECT_GO" get github.com/xxx/yyy@<已确认且兼容项目Go的固定版本>
GOTOOLCHAIN=local "$PROJECT_GO" mod tidy
# 核对差异，保持项目 go/toolchain 声明及实际工具链不变
```
3. 如果上游未修复，且已有授权允许替换依赖，可用 replace 指向已获准的兼容修复版本。
```
// go.mod
replace github.com/xxx/yyy => github.com/myfork/yyy v1.0.1-arm64fix
```

### 验证方式

```bash
# 在可用arm64执行机上运行，交叉编译不代表已运行
GOTOOLCHAIN=local GOOS=linux GOARCH=arm64 "$PROJECT_GO" test ./...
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

先核对项目现有 SDK 注册和 arm64 目标配置。确需变更 WORKSPACE/MODULE.bazel 的 rules_go 版本时，在已有授权范围内选用兼容项目 Go 的固定版本。缺少授权时记录缺口，保留项目 Go SDK。

```python
# WORKSPACE 或 MODULE.bazel
# 旧版本
# go_rules_version = "v0.29.0"

# 填入直接确认或依据统一委托自动选择、记录且兼容项目Go的固定版本
go_rules_version = "<已确认版本>"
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

1. 将依赖复制到 ARM 服务器的本轮 `WORK_DIR`，保留源依赖只读。
2. 按[本地依赖验证流程](../../SKILL.md#213-复用已授权本地路径)只在临时验证副本中将 `replace` 指向该依赖副本。
3. 需要交付持久依赖修改时，核对可复现的远程仓库和固定版本：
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
