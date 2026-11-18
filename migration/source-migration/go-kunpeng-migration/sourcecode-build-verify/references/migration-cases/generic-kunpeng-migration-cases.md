# 通用 ARM 适配案例库

> 本文件是通用 ARM 适配案例的详细修复方法。所有案例先核对来源与阶段 3 决策：Native/独立 C/C++ 继续原生成/委托流程；手写 Plan9 返回阶段 4.2.2 和语料核查；CGO 沿用 `SIMD_STRATEGY`。案例用于定位，不授权自动改方案。通过 [generic-kunpeng-migration-index.md](generic-kunpeng-migration-index.md) 路由定位案例 ID 后，按 ID 查看完整修复方法。

> **当前项目约束优先**：全部示例使用项目已锁定的 Go 版本/发行方；Go 1.16 等旧版本补齐对应 `// +build` 标签，不默认升级。普通 Plan9 按阶段 4 的模板/生成与 WORD 授权流程处理，复杂函数不因复杂度排除；Sonic Native 不进入这些手写汇编案例。引用的既有授权包括阶段 3 直接决定及真实统一委托；委托内选项自行选择并登记，缺逐项确认不等于缺授权。明确禁止、真实权限或资源缺口按[无人值守执行规则](../../../SKILL.md#35-无人值守执行)处理。纯 Go 是正确性对照和实测候选，不能未经性能比较宣称优化完成。

---

## GENERIC-01：Go 汇编文件缺少 arm64 版本

### 错误现象与定位

可能表现为 `build constraints exclude all Go files`、缺少汇编符号，或错误选择源文件后的 `asm: unknown instruction`。`_amd64.s` 在正常 arm64 文件选择中会被排除；先核对实际 GOOS/GOARCH、文件后缀、build tags、Go 声明及源码来源，不能由一条报错断定缺少实现。Native 生成物返回原生成流程。

### 修复方法

先读取阶段 3 用户决策与阶段 4 改造记录。需要补齐手写 Plan9 时回到 [4.2.2](../../../source-migration-scan/SKILL.md)，按[语料接入说明](../../../source-migration-scan/references/plan9-corpus-integration.md)核对具体形式、ABI 和验证计划；本案例不提供独立指令替换表。

**方法一：已选择手写 arm64 汇编**

按函数语义创建对应实现，保留原 amd64 文件与声明，不能把 x86 文件复制后机械替换助记符。优先评估已有可信 arm64 实现与模板；无合适模板时生成新的等价实现，函数复杂度、调用或栈帧不是排除条件，按风险增加验证。字节反转参考 S23/S24，位计数参考相应 S 规则；须带上宽度、flags、零输入等条件，不将 `POPCNT` 机械替换为向量计数。完整 ABI0 示例见[迁移参考 §6.1](../../../source-migration-scan/references/go-plan9-asm-amd64-to-arm64-reference.md)。项目 Go 缺少所需指令助记符时，使用支持的等价序列；确需 WORD 先核对阶段 3 授权，依照阶段 4 的可追溯编码与校验路线生成；缺少 WORD 授权时保留该候选缺口，继续已有授权内的等价路线，保持项目 Go 版本。

**方法二：已选择纯 Go 替代**

保留 amd64 汇编，将其无函数体声明限制为 amd64；arm64 文件提供带函数体的等价实现。纯 Go 是正确性对照与实测候选，不能未经测试或因实现简单就宣布性能目标完成。以下示例假设原接口为 `Bswap32`，实际名称、签名和 OS/tag 条件沿用项目（Go 1.16 等旧版需同时补 `// +build` 行）：

```go
// src/math/byteswap_amd64.go
//go:build amd64

package math

func Bswap32(v uint32) uint32
```

```go
// src/math/byteswap_arm64.go
//go:build arm64
// +build arm64

package math

import "math/bits"

func Bswap32(v uint32) uint32 {
    return bits.ReverseBytes32(v)
}
```

不要同时保留 arm64 可见的无函数体声明，或新建无约束实现导致与 amd64 重复定义。既有其他架构回退保留原来的约束。

### 验证方式

按项目实际工具链分别构建 linux/amd64 与 linux/arm64，核对符号和文件选择；适用时运行 asmdecl 检查，并在对应架构执行单元/差分测试。纯 Go 替代仍需验证语义与性能，交叉编译成功不能作为目标运行通过。规则、方案、条件及验证结果写回 `fix_history.txt`。

---

## GENERIC-02：CGO 代码中使用 x86 AVX intrinsics

### 错误现象

```
src/cgo/simd.go:15:10: could not determine kind of name for C._mm256_loadu_ps
```
或
```
error: 'immintrin.h' file not found
```

### 根因

CGO 代码（Go 文件中 `import "C"` 的 C 部分）使用了 x86 AVX/SSE intrinsics（`_mm256_*`、`_mm_*` 函数），这些函数在 ARM 平台上不可用。

### 修复方法

按阶段 3 已选 `SIMD_STRATEGY` 隔离；下例仅演示 `neon` 方案，不能覆盖 `ksl`/`disable` 决策，也不用于 Native 生成物。生产实现须补齐尾部边界；这里的循环只适用于满足整组长度前提的输入：

```go
// src/cgo/simd.go
package cgo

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

### 验证方式

```bash
# ARM 原生编译
CGO_ENABLED=1 go build ./...
```

交叉编译命令模板（含 CC/CXX 完整参数）见 [environment-prepare/references/build-tools-reference.md](../../../environment-prepare/references/build-tools-reference.md) 的"CGO 交叉编译"节。

---

## GENERIC-03：CGO 代码中使用 x86 内联汇编

### 错误现象

```
error: unknown register name 'cpuid' in asm
```
或
```
error: invalid output constraint '=a' in asm
```

### 根因

CGO 代码中使用 `__asm__` 或 `asm volatile` 引用了 x86 专属汇编指令（如 `cpuid`、`rdtsc`、`mfence`）。

### 修复方法

用架构宏隔离，arm64 侧使用 ARM 等价指令或 GCC 内置函数：

```c
#if defined(__x86_64__)
// x86 内联汇编
static inline uint64_t rdtsc() {
    uint64_t lo, hi;
    __asm__ volatile("rdtsc" : "=a"(lo), "=d"(hi));
    return (hi << 32) | lo;
}
#elif defined(__aarch64__)
// ARM 等价：读取虚拟计数器
static inline uint64_t rdtsc() {
    uint64_t val;
    __asm__ volatile("mrs %0, cntvct_el0" : "=r"(val));
    return val;
}
#else
// 跨平台替代
#include <time.h>
static inline uint64_t rdtsc() {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (uint64_t)ts.tv_sec * 1000000000 + ts.tv_nsec;
}
#endif
```

---

## GENERIC-04：build tags 缺少 arm64 分支

### 错误现象

```
build constraints exclude all Go files in src/arch/
```

### 根因

目录下仅有 `//go:build amd64` 的文件，缺少 `//go:build arm64` 的对应文件，导致在 arm64 平台上编译时该目录无可用 Go 文件。

### 修复方法

1. 检查文件内容是否真的架构相关：
   - 如果是平台无关代码，移除 build tags 或改为 `//go:build !386`
   - 如果是平台相关代码，创建 arm64 版本

2. 创建 arm64 版本文件：

```go
// 原有：src/arch/cache_amd64.go
//go:build amd64
// +build amd64

package arch

func CacheLineSize() int {
    return 64
}
```

```go
// 新增：src/arch/cache_arm64.go
//go:build arm64
// +build arm64

package arch

func CacheLineSize() int {
    return 128 // 鲲鹏处理器 cache line
}
```

---

## GENERIC-05：CGO 交叉编译缺少 C 交叉编译器

### 错误现象

```
cgo: C compiler "aarch64-linux-gnu-gcc" not found
```

### 根因

在 x86 环境上使用 `GOOS=linux GOARCH=arm64 go build` 编译含 CGO 的项目，需要 C 交叉编译器 `aarch64-linux-gnu-gcc`，但环境中未安装。

### 修复方法

**方案一：安装 C 交叉编译器**

```bash
# CentOS/RHEL
yum install gcc-aarch64-linux-gnu

# Ubuntu/Debian
apt-get install gcc-aarch64-linux-gnu g++-aarch64-linux-gnu

# 验证
aarch64-linux-gnu-gcc --version
```

然后使用正确的环境变量编译：

```bash
CGO_ENABLED=1 GOOS=linux GOARCH=arm64 \
  CC=aarch64-linux-gnu-gcc \
  CXX=aarch64-linux-gnu-g++ \
  go build -o bin/app ./cmd/app
```

**方案二：改在 ARM 服务器上原生编译**

如果无法安装交叉编译器，直接在鲲鹏服务器上编译：

```bash
# 在鲲鹏服务器上
CGO_ENABLED=1 go build -o bin/app ./cmd/app
```

---

## GENERIC-06：Go 汇编指令在 arm64 上语法不兼容

### 错误现象

```text
asm: bad assembly
src/foo_arm64.s:10: asm: instruction doesn't use operand 0
```

### 修复方法

1. 确认报错来源是手写 Plan9，读取实际 Go 版本/分支、阶段 3 已选方案、阶段 4 语料与风险记录；Native 返回生成流程，CGO/GAS 使用自身语法。
2. 回到 [4.2.2](../../../source-migration-scan/SKILL.md)，按[语料接入说明](../../../source-migration-scan/references/plan9-corpus-integration.md)查询具体源形式及所选路线，核对项目版本的 Go arm64 汇编器语法与指令语义，区分语法/操作数错误与当前 Go 不支持的助记符：前者按对应版本修正，后者选择等价指令序列或已获阶段 3 授权的 WORD 生成路线，不升级项目 Go。`MOVDQ2Q`、`PEXTRD`、`POR` 等不能仅按名称改成标量 `MOVD/MOVW/ORR`；必须保留源寄存器类别、元素选择、位宽与高位语义，GAS 与 Go 汇编不能机械互换。
3. 在已选方案内修正并更新规则条件、编码依据及验证计划；缺少命名形式不自动切换 WORD、纯 Go 或工具链。未覆盖形式记录缺口，不靠通过汇编来推定等价。

### 验证方式

按项目命令执行两架构构建和适用的 `go vet` asmdecl 检查，再执行目标机差分、适用的专项与性能验证。`go vet` 不是“单独编译汇编文件”，其通过不能证明语义正确；模板命中不能代替这些检查。结果写回阶段 4/5 改造记录。

---

## GENERIC-07：vendor 预编译 .so 为 x86 架构

### 错误现象

```
error adding symbols: File in wrong format
```
或
```
cannot find -lxxx
```

### 根因

vendor 目录中的预编译 C 库（`.so`/`.a`）为 x86_64 架构，ARM 链接器无法处理。

### 修复方法

1. 确认二进制架构：
```bash
file vendor/lib/libxxx.so
# 若输出 "x86-64" 则不兼容
```

2. 替换为 ARM 版本：
   - 从依赖官方获取 ARM 预编译包
   - 从源码编译 ARM 版本并替换
   - 没有已授权且可用的替换来源时记录 ARM 路径缺口，继续独立目标

3. 修改 CGO LDFLAGS 指向 ARM 版本库路径（如有需要）

### 验证方式

```bash
file vendor/lib/libxxx.so
# 期望输出：ELF 64-bit LSB shared object, ARM aarch64
```

---

## GENERIC-08：unsafe.Pointer 操作在 arm64 上行为不一致

### 错误现象

```
panic: runtime error: invalid memory address or nil pointer dereference
```
或运行时出现数据损坏

### 根因

使用 `unsafe.Pointer` 进行指针转换时，假设了特定的内存布局或指针大小。虽然 amd64 和 arm64 指针均为 64 位，但内存对齐和结构体布局可能不同。

### 修复方法

1. 避免假设结构体字段偏移量，使用 `unsafe.Offsetof` 获取
2. 避免直接操作指针为特定类型，使用 `reflect` 包
3. 确保内存对齐使用 `unsafe.Alignof` 检查

```go
// 问题：假设字段偏移
ptr := unsafe.Pointer(uintptr(basePtr) + 8) // 假设第二个字段在 8 字节偏移

// 修复：使用 unsafe.Offsetof
ptr := unsafe.Pointer(uintptr(basePtr) + unsafe.Offsetof(struct.field))
```

---

## GENERIC-09：CGO 头文件引用 x86 专属头文件

### 错误现象

```
fatal error: immintrin.h: No such file or directory
```

### 根因

CGO 代码引用了 x86 专属头文件（`<immintrin.h>`、`<emmintrin.h>`、`<xmmintrin.h>`、`<cpuid.h>`），这些头文件在 ARM 平台上不存在。

### 修复方法

用 `#if defined(__x86_64__)` 包裹 x86 头文件引用，arm64 侧按已选策略决定所需头文件。下例只适用于 `SIMD_STRATEGY=neon`；KSL/禁用路径沿用各自实现，头文件替换本身不能转换调用语义：

```c
#if defined(__x86_64__)
#include <immintrin.h>
#elif defined(__aarch64__)
#include <arm_neon.h>
#endif
```

---

## GENERIC-10：Go 模块依赖含 x86 汇编需提供 arm64 实现

### 错误现象与定位

依赖包在 arm64 下因构建约束没有可用文件或缺少符号。先核对实际采用的模块版本、vendor/replace 路径及文件选择，不对整个模块缓存中任意同名版本套用结论。

### 修复方法

1. 复用阶段 2/3 的依赖信息和已确认方案，检查该实际版本是否已有等价 arm64/Go 实现；已有实现时先修正声明或构建选择。同时可查看依赖较新版本是否已添加 arm64 支持，仅作为候选记录。
2. 用户已确认切换到特定版本/分支时按该记录处理并核对双架构兼容；不执行无条件 `@latest` 更新，也不覆盖已确认的工具链/依赖版本。上游已修复时，在已有授权内选择同时兼容项目 Go 与双架构的固定版本；缺少授权时记录候选和受影响项。
3. 已选择补齐手写 Plan9 时按 GENERIC-01、阶段 4.2.2 和语料条件实施；普通依赖中的 Native 生成物仍由原工具流程处理，不能因位于依赖包中改归手写汇编。可在已有授权内补全工作副本的 arm64 实现，或用 `replace` 指向已获准的兼容修复版本。
4. 纯 Go、fork、功能禁用或版本切换只有在既有确认范围内才执行；功能降级仅在阶段 3 明确允许时通过配置处理，并记录未达性能/功能目标，不能把禁用当成优化完成。需改变方案时交主编排补齐决策，保留现有实现与未解决项。

更新实际模块来源、文件/函数、规则与方案记录，重新执行双架构构建及目标机语义/专项验证；依赖包“出现了 arm64 文件”不是验证通过。

```bash
# 检查依赖是否有 arm64 文件
# 使用已确认的实际依赖目录，不扫描整个模块缓存
rg --files "$DEPENDENCY_SOURCE_DIR" -g '*_arm64*'

# 阶段 3 确认后，用项目工具链选择固定兼容版本
GOTOOLCHAIN=local "$PROJECT_GO" get github.com/xxx/yyy@<已确认固定版本>
# 核对 go.mod/go.sum；保持项目 go/toolchain 声明和实际 Go 版本不变

# 使用 replace 指向 fork 版本
# go.mod:
# replace github.com/xxx/yyy => github.com/myfork/yyy v1.0.0-arm64
```
