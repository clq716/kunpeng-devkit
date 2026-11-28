# 通用 ARM 适配案例库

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

**方法一：创建 arm64 对应汇编文件（性能优先）**

1. 复制 amd64 汇编文件为 arm64 版本：
```bash
cp src/math/byteswap_amd64.s src/math/byteswap_arm64.s
```

2. 修改 arm64 版本中的指令为 ARM 等价指令：

| x86 指令 | ARM 等价 |
|---------|---------|
| `BSWAP` | `REV` |
| `POPCNT` | 纯 Go `math/bits.OnesCount` 或向量 `VCNT` + 归约（向量 `VCNT` 不可直接替换标量） |
| `LZCNT` | `CLZ` |
| `BSF` | `RBIT` + `CLZ` |
| `MOVD` (x86) | `MOVD` (arm64，但操作数格式不同) |

3. 确保文件头部 build tags 正确：
```
//go:build arm64

#include "textflag.h"
```

**纯 Go 基线或回退**

已有可行 SVE 方案时，继续按[算子迁移流程](../../../references/plan9-operator-workflow.md)生成和实测。

1. 保留 amd64 汇编文件
2. 创建跨平台的纯 Go 实现文件（无 build tags 或 `//go:build !amd64`）：

```go
// src/math/byteswap_generic.go
//go:build !amd64

package math

func Bswap32(v uint32) uint32 {
    return v<<24 | v>>24 | (v&0xFF00)<<8 | (v&0xFF0000)>>8
}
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

package arch

func CacheLineSize() int {
    return 64
}
```

```go
// 新增：src/arch/cache_arm64.go
//go:build arm64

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

1. 参考 Go 汇编手册（`go/doc/asm.html`）确认 arm64 支持的指令
2. 常见 arm64 汇编指令修正：

| 错误写法 | 正确写法（arm64） | 说明 |
|---------|-----------------|------|
| `MOVDQ2Q` | `MOVD` | arm64 无此指令 |
| `PEXTRD` | `MOVW` | 提取操作用 MOV |
| `POR` | `ORR` | 按位或 |

3. 确保 arm64 汇编文件头部有 `#include "textflag.h"`（如需要）

### 验证方式

```bash
# 单独编译汇编文件验证
GOOS=linux GOARCH=arm64 go vet ./src/foo/
```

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
   - 向用户提问获取 ARM 版本路径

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
2. **升级依赖版本**：如果上游已修复，升级到支持 arm64 的版本
3. **fork 并补全 arm64 实现**：fork 依赖仓库，添加 arm64 汇编文件，用 `replace` 指向 fork 版本
4. **禁用该功能**：如果是可选功能，通过编译标签或配置禁用

```bash
# 检查依赖是否有 arm64 文件
find $(go env GOMODCACHE)/github.com/xxx/yyy* -name "*_arm64*" | head -5

# 升级依赖
go get github.com/xxx/yyy@latest

# 使用 replace 指向 fork 版本
# go.mod:
# replace github.com/xxx/yyy => github.com/myfork/yyy v1.0.0-arm64
```
