# 通用 ARM 适配案例库

> 索引入口：[generic-kunpeng-migration-index.md](generic-kunpeng-migration-index.md)（按索引行号分段读取）。
> 统一验证方式：修完按 [sourcecode-build-verify/SKILL.md](../../SKILL.md) 第 1 节跑 1 次 `go_verify_gate.py pkg --stage quick`，并记一条 `state_manager.py fix`；新增 `*_arm64.s` 时再按 [plan9-operator-workflow.md](../../../source-migration-scan/references/plan9/plan9-operator-workflow.md) 第 3 节用 `state_manager.py entry` 登记。各案例不再重复这段。

## GENERIC-01：Go 汇编文件缺少 arm64 版本

### 错误现象

```
src/math/byteswap_amd64.s:6: asm: unknown instruction MOVD
```

### 根因

Go 汇编文件是平台特定的。文件名含 `_amd64.s` 的汇编文件用了 x86 专属指令，arm64 上无法识别；缺少对应的 `*_arm64.s` 时该包在 arm64 上没有可用汇编实现。

### 修复方法

按 [plan9-operator-workflow.md](../../../source-migration-scan/references/plan9/plan9-operator-workflow.md) 生成并验证对应的 `*_arm64.s`，严禁回退为纯 Go 实现。

`x86` 汇编文件要经 `plan9-cfg` 提取 CPG 后按三库资产匹配，用 `c2plan9.py` 编译 freestanding C 产出 `*_arm64.s`；只有 `<= 45` 行无循环短叶可参照 `atoms/abi-patterns/` 手写。新增文件与对应 Go 声明都要带 `//go:build arm64` 与 `// +build arm64`（包内有 `noasmtest`/`purego` 兜底文件时写成互斥标签），原 `*_amd64.s` 保持不动。

## GENERIC-02：CGO 代码中使用 x86 AVX intrinsics

### 错误现象

```
src/cgo/simd.go:15:10: could not determine kind of name for C._mm256_loadu_ps
```

### 根因

CGO 的 C 部分用了 x86 AVX/SSE intrinsics（`_mm256_*`、`_mm_*`），这些函数在 ARM 上不存在。

### 修复方法

用架构宏隔离，arm64 侧改用 NEON。示例写在 cgo preamble 里：

```go
// src/simd/simd.go
package simd

/*
#include <stdint.h>

#if defined(__x86_64__)
#include <immintrin.h>
void simd_add(float* a, float* b, float* c, int n) {
    __m256 va, vb, vc;
    for (int i = 0; i < n; i += 8) {
        va = _mm256_loadu_ps(a + i);
        vb = _mm256_loadu_ps(b + i);
        vc = _mm256_add_ps(va, vb);
        _mm256_storeu_ps(c + i, vc);
    }
}
#elif defined(__aarch64__)
#include <arm_neon.h>
void simd_add(float* a, float* b, float* c, int n) {
    float32x4_t va, vb, vc;
    for (int i = 0; i < n; i += 4) {
        va = vld1q_f32(a + i);
        vb = vld1q_f32(b + i);
        vc = vaddq_f32(va, vb);
        vst1q_f32(c + i, vc);
    }
}
#else
void simd_add(float* a, float* b, float* c, int n) {
    for (int i = 0; i < n; i++) c[i] = a[i] + b[i];
}
#endif
*/
import "C"
```

独立 C/C++ 源码的适配委托 `cpp-kunpeng-migration`，按 [cpp-delegation.md](../../../source-migration-scan/references/cpp-delegation.md) 执行。交叉编译参数见 [build-tools-reference.md](../../../environment-prepare/references/build-tools-reference.md) 的「Go 工具链（arm64）」。

## GENERIC-03：CGO 代码中使用 x86 内联汇编

### 错误现象

```
error: unknown register name 'cpuid' in asm
error: invalid output constraint '=a' in asm
```

### 根因

CGO 代码用 `__asm__` 或 `asm volatile` 引用了 x86 专属汇编指令（`cpuid`、`rdtsc`、`mfence`）。

### 修复方法

用架构宏隔离，arm64 侧改用 ARM 等价指令或 C 标准库：

```c
#if defined(__x86_64__)
static inline uint64_t rdtsc(void) {
    uint64_t lo, hi;
    __asm__ volatile("rdtsc" : "=a"(lo), "=d"(hi));
    return (hi << 32) | lo;
}
#elif defined(__aarch64__)
static inline uint64_t rdtsc(void) {
    uint64_t val;
    __asm__ volatile("mrs %0, cntvct_el0" : "=r"(val));
    return val;
}
#else
#include <time.h>
static inline uint64_t rdtsc(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (uint64_t)ts.tv_sec * 1000000000 + ts.tv_nsec;
}
#endif
```

落点只有两处：cgo preamble，或 `$WORK_DIR/build/csrc/`。Go 包目录下遗留 `.c` 文件会被 `state_manager.py gate` 拦截。

## GENERIC-04：build tags 缺少 arm64 分支

### 错误现象

```
build constraints exclude all Go files in src/arch/
```

### 根因

目录下只有 `//go:build amd64` 的文件，缺少 arm64 对应文件，arm64 上该目录没有可用 Go 文件。

### 修复方法

1. 先看文件名是否已经带架构后缀。`cache_amd64.go` 这类文件即使删掉文件头的 build tags 也仍然只对 amd64 生效，改标签解决不了问题，必须新增 `cache_arm64.go`。
2. 新增文件与原文件语义保持一致，头部写 `//go:build arm64` 与 `// +build arm64`：

```go
// 原有：src/arch/cache_amd64.go
//go:build amd64
// +build amd64

package arch

func CacheLineSize() int { return 64 }
```

```go
// 新增：src/arch/cache_arm64.go
//go:build arm64
// +build arm64

package arch

func CacheLineSize() int { return 64 } // 取值必须与 amd64 实现一致
```

3. 包内存在 `noasmtest`/`purego`/`noasm` 兜底文件时，实现文件写成双兼容头 `//go:build arm64 && !noasmtest` + `// +build arm64,!noasmtest`；旧的裸 `!amd64` 回退升级为 `(!amd64 && !arm64) || noasmtest`。
4. 只对平台无关代码才考虑放宽标签，且必须确认文件名不含架构后缀。

## GENERIC-05：CGO 交叉编译缺少 C 交叉编译器

### 错误现象

```
cgo: C compiler "aarch64-linux-gnu-gcc" not found
```

### 根因

在 x86 主机上用 `GOOS=linux GOARCH=arm64 go build` 编译含 CGO 的项目，需要 C 交叉编译器，环境中未安装。

### 修复方法

不在排错阶段直接装系统包。阶段 1 的 `tool_installer.py` 会按 `missing_c_compiler` 自动安装（arm 主机装 `gcc`，x86 交叉装 `gcc-aarch64-linux-gnu`）；装不上时该项写进 `stage_1_pending_items.md`，在阶段 3 决策后手动补装并重跑预检。

装好后按 [build-tools-reference.md](../../../environment-prepare/references/build-tools-reference.md) 的「Go 工具链（arm64）」交叉编译说明设置 `CC` 与 `CXX`。装不了交叉编译器时改在鲲鹏主机上原生编译：`CGO_ENABLED=1 go build -o bin/app ./cmd/app`。

## GENERIC-06：Go 汇编指令在 arm64 上语法不兼容

### 错误现象

```
asm: bad assembly
src/foo_arm64.s:10: asm: instruction doesn't use operand 0
```

### 根因

`arm64` 汇编文件用了错误的助记符或操作数格式。Go 汇编在 arm64 与 amd64 上是两套指令集。

### 修复方法

1. 指令等价写法用 `scripts/isa_lookup.py` 查 `atoms/isa-mapping.csv`，不要手翻大表。
2. 助记符拼写核对 `$GOROOT/src/cmd/asm/internal/asm/testdata/arm64.s`，不要凭记忆手写。
3. 常见修正：

| 错误写法 | 正确写法（arm64） | 说明 |
|---------|-----------------|------|
| `MOVDQ2Q` | `MOVD` | arm64 无此指令 |
| `PEXTRD` | `MOVW` | 取 32 位到通用寄存器；arm64 的 `MOVW` 是 32 位，amd64 的 `MOVW` 是 16 位 |
| `POR` | `ORR` | 按位或 |

4. 改完重新经 `c2plan9.py` 生成，不要手改已生成的 `WORD` 与栈帧头。

## GENERIC-07：vendor 预编译 .so 为 x86 架构

### 错误现象

```
error adding symbols: File in wrong format
cannot find -lxxx
```

### 根因

vendor 目录里的预编译 C 库（`.so`/`.a`）是 x86_64 架构，ARM 链接器无法处理。

### 修复方法

1. 确认架构：`file vendor/lib/libxxx.so`，输出含 `x86-64` 即不兼容。
2. 换成 ARM 版本：从依赖官方取 ARM 预编译包，或从源码编译；两者都拿不到时向用户提问要 ARM 版本路径。
3. 按 [kunpeng-confirmed-write.md](../../../dependency-analysis/references/kunpeng-confirmed-write.md) 的 `state_manager.py switch` 流程切换依赖，不要直接改 `go.mod` 或 `CGO_LDFLAGS`。

架构核对是本库的通用判据：`file` 期望输出 `ELF 64-bit LSB shared object, ARM aarch64`（可执行文件为 `ELF 64-bit LSB executable, ARM aarch64`）。其余案例的架构核对都以此为准。

## GENERIC-08：unsafe.Pointer 操作在 arm64 上行为不一致

### 错误现象

```
panic: runtime error: invalid memory address or nil pointer dereference
```

或运行时出现数据损坏。

### 根因

用 `unsafe.Pointer` 做转换时假设了特定的内存布局。amd64 与 arm64 指针都是 64 位，但结构体对齐与字段偏移可能不同。

### 修复方法

1. 字段偏移用 `unsafe.Offsetof` 取，不要写死常量；涉及宿主结构体时先跑 `go_layout_probe.py inspect` 拿真实偏移。
2. 对齐用 `unsafe.Alignof` 核对。
3. 按字段名访问用 `reflect` 时放在初始化或冷路径，热路径禁止函数变量间接调用（见 [arm64-performance-patterns.md](../../../source-migration-scan/references/plan9/arm64-performance-patterns.md) 规则 1）。

```go
type header struct {
    magic uint32
    len   uint32
}

// 问题：假设第二个字段在 8 字节偏移
h := (*header)(basePtr)
ptr := unsafe.Pointer(uintptr(basePtr) + 8)

// 修复：用真实偏移
ptr := unsafe.Pointer(uintptr(basePtr) + unsafe.Offsetof(h.len))
```

## GENERIC-09：CGO 头文件引用 x86 专属头文件

### 错误现象

```
fatal error: immintrin.h: No such file or directory
```

### 根因

CGO 引用了 x86 专属头文件，ARM 上不存在。常见的有 `<immintrin.h>`、`<emmintrin.h>`、`<xmmintrin.h>`、`<cpuid.h>`。

### 修复方法

隔离写法与 GENERIC-02 相同：`#if defined(__x86_64__)` 包住 x86 头文件，`#elif defined(__aarch64__)` 引用 `<arm_neon.h>`。按 GENERIC-02 的示例改即可。

## GENERIC-10：Go 模块依赖含 x86 汇编需提供 arm64 实现

### 错误现象

```
go: building for linux/arm64: no Go files due to build constraints
github.com/xxx/yyy
```

### 根因

依赖模块只有 amd64 汇编实现，缺少 arm64 版本，arm64 上该模块没有可用文件。

### 修复方法

1. 查依赖是否已有 arm64 文件：

```bash
find "$(go env GOMODCACHE)"/github.com/xxx/yyy* -name "*_arm64*" | head -5
```

2. 上游已支持 arm64 时升级到已修复的版本，版本号钉死，不用 `@latest`（见 [download-verification.md](../../../environment-prepare/references/download-verification.md)）。
3. 上游未修复时 fork 并补齐 arm64 实现，再按 [kunpeng-confirmed-write.md](../../../dependency-analysis/references/kunpeng-confirmed-write.md) 的 `state_manager.py switch` 流程切换：`--action plan` 备份受影响文件，逐项向用户确认后执行切换，再 `record` 与 `verify`。不要直接改 `go.mod`。
4. 不存在「用编译标签或配置禁用该功能」这一选项：可迁移的 `amd64` `.s` 必须产出并验证 `*_arm64.s`，禁用或回退纯 Go 都会被 `state_manager.py gate` 拦截。
