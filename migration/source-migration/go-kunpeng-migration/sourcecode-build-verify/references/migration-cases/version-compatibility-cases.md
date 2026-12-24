# 版本兼容性案例库

> 索引入口：[version-compatibility-index.md](version-compatibility-index.md)（按索引行号分段读取）。
> 统一验证方式：修完按 [sourcecode-build-verify/SKILL.md](../../SKILL.md) 第 1 节跑 1 次 `go_verify_gate.py pkg --stage quick`，并记一条 `state_manager.py fix`。各案例不再重复这段。

## VERSION-01：Go 版本过低不支持 arm64 特性

### 错误现象

```
go: go.mod requires go >= 1.21
src/main.go:10:2: undefined: min
```

### 根因

`go.mod` 声明的 Go 版本高于鲲鹏环境上安装的版本，缺少新版本引入的内置函数或语言特性。

### 修复方法

只升级工具链，不改项目代码。按 [build-tools-reference.md](../../../environment-prepare/references/build-tools-reference.md) 的「Go 工具链（arm64）」下载对应版本，解压到 `/opt/kunpeng-migration/tools/go<版本>/`，用 `tool_registry.py register --key go` 或 `go-add` 登记，再重跑 `preflight_scan.py --stage-reports 1` 刷新 `preflight.json` 与 `PROJECT_GO`。

三条硬约束：

- 不覆盖 `/usr/local/go`，也不全局 `export GOROOT`；多版本共存靠切换 `PATH`。
- 不降级 `go.mod` 的 `go` 指令，也不为迁就旧版本改写泛型、`min`/`max` 等语法。阶段 5 的 `compat_go` 兼容构建已经覆盖低版本场景。
- `plan9-cfg` 提取器要求 `Go >= 1.23`，升级时一并满足；版本按 `go.mod` 确定，规则见 [build-tools-reference.md](../../../environment-prepare/references/build-tools-reference.md)。

## VERSION-02：CGO 依赖的 C 库版本与 ARM 环境不匹配

### 错误现象

```
undefined reference to `xxx_function'
/version/libxxx.so: undefined symbol: xxx_function
```

### 根因

CGO 依赖的 C 库版本与项目预期不一致：ARM 环境上的库过旧缺少符号，或从源码编译的 ARM 版本与 x86 版本 API 不同。

### 修复方法

1. 确认项目需要的库版本：`grep -rn '#cgo.*LDFLAGS' --include="*.go" "$PROJECT_ROOT"`。
2. 从源码编译指定版本，装到任务目录内，不写系统目录：

```bash
cd "$WORK_DIR/downloads"
# 直连 github 不可达时按 build-tools-reference.md 的镜像约定取源码
git clone <镜像或代理前缀>/<owner>/libxxx.git
cd libxxx && git checkout <所需版本 tag>
cmake -B build -DCMAKE_INSTALL_PREFIX="$WORK_DIR/build/deps/libxxx"
cmake --build build -j "$(nproc)"
```

3. `go.mod` 与 `#cgo LDFLAGS` 指向新路径的改动按 [kunpeng-confirmed-write.md](../../../dependency-analysis/references/kunpeng-confirmed-write.md) 的 `state_manager.py switch` 流程走。
4. 确实需要装到系统目录时，不要在任务内 `sudo make install`，写进交付报告的「必须执行」项由用户执行。

### 验证方式

```bash
file "$WORK_DIR/build/deps/libxxx/lib/libxxx.so"   # 期望 ELF 64-bit LSB shared object, ARM aarch64
nm -D "$WORK_DIR/build/deps/libxxx/lib/libxxx.so" | grep xxx_function
```

## VERSION-03：Go 模块依赖版本在 arm64 上有已知 bug

### 错误现象

```
panic: runtime error: invalid memory address
github.com/xxx/yyy.funcName(...)
```

### 根因

依赖模块在特定版本上存在 arm64 平台的已知缺陷（unsafe 操作、汇编实现不正确等）。

### 修复方法

1. 查依赖的 issue tracker 是否有 arm64 相关修复。
2. 上游已修复时升级到修复版本，版本号钉死，不用 `@latest`（见 [download-verification.md](../../../environment-prepare/references/download-verification.md)）。
3. 上游未修复时 fork 并修复，再按 [kunpeng-confirmed-write.md](../../../dependency-analysis/references/kunpeng-confirmed-write.md) 的 `state_manager.py switch` 流程切换（`--kind replace` 或 `--kind branch`），逐项向用户确认后执行。不要直接改 `go.mod`。

## VERSION-04：Bazel rules_go 版本过旧不支持 arm64

### 错误现象

```
no such target '@io_bazel_rules_go//go/toolchain:linux_arm64'
```

### 根因

Bazel 项目用的 `rules_go` 版本过旧，不支持 arm64 工具链。

### 修复方法

`rules_go` 需 `>= v0.31.0`（推荐 `v0.39.1+`），版本选择、资产名与校验和按 [build-tools-reference.md](../../../environment-prepare/references/build-tools-reference.md) 的 Bazel 段与 [download-verification.md](../../../environment-prepare/references/download-verification.md) 核对，不要凭版本号拼 URL。

`.bazelrc` 补 arm64 配置：

```bash
build:linux_arm64 --platforms=@io_bazel_rules_go//go/toolchain:linux_arm64
```

### 验证方式

```bash
bazel build //... --config=linux_arm64 --verbose_failures
```

## VERSION-05：Go 模块 replace 指向的本地路径在 ARM 上不存在

### 错误现象

```
go: replacing github.com/xxx/yyy: directory /path/to/local does not exist
```

### 根因

`go.mod` 的 `replace` 指向 x86 开发环境的本地路径，该路径在 ARM 主机上不存在。

### 修复方法

1. 把本地依赖同步到 ARM 主机上任务目录内的位置。
2. 按 [kunpeng-confirmed-write.md](../../../dependency-analysis/references/kunpeng-confirmed-write.md) 的 `state_manager.py switch` 流程切换：本地路径用 `--kind path`，改远程 ARM 分支用 `--kind branch`，改下载地址用 `--kind url`。先 `--action plan` 备份受影响文件，逐项向用户确认后执行，再 `record` 与 `verify`。不要直接改 `go.mod`。

## VERSION-06：CGO 编译器版本不兼容导致链接失败

### 错误现象

```
ld.lld: error: incompatible object file
/usr/bin/ld: cannot use 'xxx.o' with output
```

### 根因

CGO 用的 C 编译器与 Go 工具链不兼容，或交叉编译时混用了 x86 与 arm64 的目标文件。

### 修复方法

1. 按 [build-tools-reference.md](../../../environment-prepare/references/build-tools-reference.md) 的「Go 工具链（arm64）」设置 `CC` 与 `CXX`。
2. 只清编译缓存：`go clean -cache`。不要执行 `go clean -modcache`：模块缓存隔离在 `$WORK_DIR/build/gomodcache`，离线环境下清掉无法恢复。
3. 确认没有混用架构：

```bash
find vendor -name "*.o" -o -name "*.a" | xargs file
```

输出按 GENERIC-07 的架构判据核对。
