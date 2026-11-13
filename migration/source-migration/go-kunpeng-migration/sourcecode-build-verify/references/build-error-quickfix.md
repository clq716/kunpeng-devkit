# 编译错误快速修复速查表

> 本文件是阶段 5 编译验证循环的**第一级错误修复查询源**：扁平表格，按错误关键字快速匹配常见问题。
>
> **查询顺序**：本速查表（第1级，快）→ [migration-cases/](migration-cases/) 案例库（第2级，详细兜底）。

---

## 使用方式

1. 从 `fix_history.txt` 所记录的本轮编译日志提取错误关键字
2. 按错误类别扫下方对应表格，匹配「错误信息」列
3. **命中** → 在阶段 3 直接决定或统一委托范围内按「修复」列自动选择、记录并执行。下列“已授权”包括真实委托覆盖的选择，缺少逐项确认不构成停止理由；明确禁止、真实权限或资源缺口按[无人值守执行规则](../../SKILL.md#35-无人值守执行)处理
4. **未命中** → 回落 [migration-cases/](migration-cases/) 案例库（第2级）

---

## Go 汇编错误

| 错误信息 | 根因 | 修复 |
|---------|------|------|
| `asm: unknown instruction` | 指令架构/语法错误，或项目 Go 尚不支持该助记符 | 回阶段 4 核对当前工具链和来源；普通 Plan9 选择支持的等价序列，确需 WORD 时核对阶段 3 授权，不升级 Go；Native 仍走专用工具 |
| `asm: bad assembly` | 汇编语法在 arm64 上不兼容 | 检查汇编指令是否为 x86 专属，提供 arm64 版本 |
| `asm: instruction doesn't use operand` | ARM 汇编指令操作数数量错误 | 参考 ARM 汇编手册修正指令格式 |
| `unrecognized instruction "CNTB"` / 任意 SVE 助记符 | Go 1.16~1.24 的 cmd/asm 无 SVE 助记符 | 改用 `WORD $0x...` 机器码；编码由 `gcc -march=armv8-a+sve` + `objdump` 提取，见 [simd-sve-migration/references/go116-word-encoding.md](../../simd-sve-migration/references/go116-word-encoding.md) |
| `compile: version "go1.16.15" does not match go tool version "go1.24.6"` | 只设了 GOROOT 或 PATH 之一，go 二进制与标准库版本错配 | `export GOROOT=<目标go> && export PATH=$GOROOT/bin:$PATH` **分两条命令**执行（同一行 `$GOROOT` 会取旧值） |
| `build constraints exclude all Go files` | 缺少 arm64 版本的源文件 | 创建 `*_arm64.go` 文件，添加 `//go:build arm64` 约束 |

## CGO 编译错误

| 错误信息 | 根因 | 修复 |
|---------|------|------|
| `could not determine kind of name for C.xxx` | CGO 引用的 C 符号在 arm64 上不可用 | 检查 C 代码是否使用 x86 专属 API，用架构宏隔离 |
| `'immintrin.h' file not found` | CGO 代码引用 x86 intrinsics 头文件 | 用 `#if defined(__x86_64__)` 包裹 `#include`，arm64 侧用 `<arm_neon.h>` 替代 |
| `'_mm256_loadu_ps' undeclared` | CGO 代码使用 x86 AVX intrinsics | 同上，arm64 侧提供 NEON 替代实现 |
| `error: unknown type name '__m256i'` | x86 AVX 类型未定义 | 用架构宏隔离，arm64 侧使用 `float32x4_t` 等 NEON 类型 |
| `cgo: C compiler "aarch64-linux-gnu-gcc" not found` | 交叉编译缺少 C 交叉编译器 | 在统一委托内自动选择准备兼容交叉编译器或使用可访问的 ARM 原生环境，记录各选项与选择；实际无法准备或访问时才记录缺口 |
| `CGO_ENABLED=0 but using C code` | CGO 代码存在但禁用了 CGO | 设置 `CGO_ENABLED=1` 并确保 C 编译器可用 |

## 链接错误

| 错误信息 | 根因 | 修复 |
|---------|------|------|
| `cannot find -lxxx` | CGO 链接的 C 库在 ARM 上不存在 | 复用已授权的 ARM 库来源或从已授权源码编译，缺少所需条件时记录缺口 |
| `undefined reference to 'xxx'` | ARM 版库缺少符号或 ABI 不匹配 | 确认 ARM 版库已就位，符号签名一致 |
| `error adding symbols: File in wrong format` | x86 `.so`/`.a` 被 ARM 链接器处理 | 检查 vendor 目录或 CGO LDFLAGS 中的库，替换为 ARM 版本 |
| `ld.lld: error: unable to find library -lxxx` | 链接器找不到 ARM 版 C 库 | 确认 `#cgo LDFLAGS: -lxxx` 指定的库已安装 ARM 版本 |

## Go 模块依赖错误

| 错误信息 | 根因 | 修复 |
|---------|------|------|
| `go: missing go.sum entry` | 所选依赖缺少校验记录 | 用锁定的项目 Go 按需整理依赖，核对 go.mod/go.sum 差异，不提升 go/toolchain 或选择 latest |
| `go: cannot find module` | 私有模块仓库无权限或不存在 | 有访问和替换授权时，在验证副本中用 `replace` 指向工作目录内的兼容依赖副本，否则记录受影响目标 |
| `go: inconsistent importing` | 依赖版本冲突 | 检查 go.mod 中的 require/replace，统一版本 |
| `module declares its path as X but was required as Y` | 模块路径不匹配 | 修正 go.mod 中的模块路径或 replace 指令 |

## Bazel 构建系统错误（rules_go）

| 错误信息 | 根因 | 修复 |
|---------|------|------|
| `no such target '@io_bazel_rules_go//go/toolchain:linux_arm64'` | 目标/SDK 未注册或规则版本不匹配 | 核对现有规则与 SDK 配置，在已有授权范围内变更兼容依赖，保持项目 Go 版本 |
| `Unrecognized option: --config=linux_arm64` | .bazelrc 未配置 arm64 段 | 在 .bazelrc 中添加 `build:linux_arm64` 配置段 |
| `Host key verification failed` | SSH 克隆私有仓库失败 | 保留现有 SSH 信任验证，记录地址和访问缺口并继续独立目标 |
| `go: download error` | Bazel go_repository 拉取私有模块失败 | 在访问与替换授权覆盖时复制本地依赖，在验证副本中指向工作目录内的副本，否则记录受影响目标 |

## 编译严格性差异

| 错误信息 | 根因 | 修复 |
|---------|------|------|
| `cannot use xxx (variable of type T1) as T2 value in assignment` | 类型大小在不同平台不同 | 使用明确宽度类型（int32/int64/uint32 等）替代 int/uint |
| `panic: runtime error: invalid memory address` | unsafe 指针操作在 arm64 上布局不同 | 检查 unsafe.Pointer 操作，避免假设内存布局 |
| `fatal error: unreachable` | 运行时检测到不安全操作 | 检查 reflect/unsafe 使用，确保跨平台安全 |
