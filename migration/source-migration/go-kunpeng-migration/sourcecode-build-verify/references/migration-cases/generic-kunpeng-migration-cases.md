# 通用 ARM 适配案例库

> **当前项目约束优先**：全部示例使用项目已锁定的 Go 版本/发行方；Go 1.16 等旧版本补齐对应 `// +build` 标签，不默认升级。普通 Plan9 按阶段 4 的模板/生成与 WORD 授权流程处理，复杂函数不因复杂度排除；Sonic Native 不进入这些手写汇编案例。引用的既有授权包括阶段 3 直接决定及真实统一委托；委托内选项自行选择并登记，缺逐项确认不等于缺授权。明确禁止、真实权限或资源缺口按[无人值守执行规则](../../../SKILL.md#35-无人值守执行)处理。纯 Go 是正确性对照和实测候选，不能未经性能比较宣称优化完成。

> 本文件是通用 ARM 适配案例的详细修复方法。通过 [generic-kunpeng-migration-index.md](generic-kunpeng-migration-index.md) 路由定位案例 ID 后，按 ID 查看完整修复方法。

---

## GENERIC-01：Go 汇编文件缺少 arm64 版本

### 错误现象

```
# 包路径
src/math/byteswap_amd64.s:6: asm: unknown instruction MOVD
```
或
```
build constraints exclude all Go files in <目录>
```

### 根因

Go 汇编文件（`*.s`）是平台特定的。文件名含 `_amd64.s` 的汇编文件使用了 x86 专属指令，Go 编译器在 arm64 上无法识别这些指令。缺少对应的 `_arm64.s` 文件时，构建约束排除所有 Go 文件。

### 修复方法

1. 回到阶段 4 的普通 Plan9 流程，核对函数语义、Go 声明、ABI 与当前项目工具链。保留 amd64 源码，按语义改写 arm64；不能把 x86 文件复制后机械替换助记符。
2. 优先评估已有可信 arm64 实现与模板；无合适模板时生成新的等价实现。函数复杂度、调用或栈帧不是排除条件，按风险增加验证。
3. 纯 Go 可作为正确性对照与实测候选，隔离原汇编声明以免重复定义；不能未经测试或因实现简单就宣布性能目标完成。
4. 项目 Go 缺少所需指令助记符时，使用支持的等价序列；确需 WORD 先核对阶段 3 授权，依照阶段 4 的可追溯编码与校验路线生成。缺少 WORD 授权时保留该候选缺口，继续已有授权内的等价路线，保持项目 Go 版本。
5. 新增声明与实现保留架构、OS、原项目标签；Go 1.16 等旧版需要对应 `// +build`。例如仅 arm64 文件的标签为：

```go
//go:build arm64
// +build arm64

```

### 验证方式

```bash
# 交叉编译验证
GOOS=linux GOARCH=arm64 go build ./...

# 原生编译验证（在 ARM 上）
go build ./...
```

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

用 C 预处理器架构宏隔离，arm64 侧使用 NEON 替代：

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

```
asm: bad assembly
src/foo_arm64.s:10: asm: instruction doesn't use operand 0
```

### 根因

arm64 汇编文件中使用了错误的指令助记符或操作数格式。Go 汇编在 arm64 和 amd64 上的指令集不同。

### 修复方法

1. 返回阶段 4 汇编参考，核对项目版本的 Go arm64 汇编器语法与指令语义；GAS 与 Go 汇编不能机械互换，向量提取、位运算和标量操作须保留原语义。
2. 区分语法/操作数错误与当前 Go 不支持助记符。前者按对应版本修正，后者选择等价指令序列或已获阶段 3 授权的 WORD 生成路线，不升级项目 Go。
3. 用项目实际工具链完成包构建和适用 `vet` 的 asmdecl 检查，再运行专项/差分和性能测试；`go vet` 不等于单独汇编或运行验证。模板命中不能代替这些检查。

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

用 `#if defined(__x86_64__)` 包裹 x86 头文件引用，arm64 侧引用 ARM 对应头文件：

```c
#if defined(__x86_64__)
#include <immintrin.h>
#elif defined(__aarch64__)
#include <arm_neon.h>
#endif
```

---

## GENERIC-10：Go 模块依赖含 x86 汇编需提供 arm64 实现

### 错误现象

```
go: building for linux/arm64: no Go files due to build constraints
github.com/xxx/yyy
```

### 根因

Go 模块依赖中包含仅适用于 amd64 的汇编文件，缺少 arm64 版本，导致在 arm64 平台上编译时该模块无可用文件。

### 修复方法

1. **检查依赖是否有 arm64 支持**：查看依赖最新版本是否已添加 arm64 支持
2. **选择兼容依赖版本**：若上游已修复，在已有授权内选择同时兼容项目 Go 与双架构的固定版本。缺少授权时记录候选和受影响项
3. **使用 arm64 修复版本**：在已有授权内补全工作副本的 arm64 实现，或用 `replace` 指向已获准的兼容修复版本
4. **功能降级**：仅在阶段 3 明确允许时通过配置处理，并记录未达性能/功能目标，不能把禁用当成优化完成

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
