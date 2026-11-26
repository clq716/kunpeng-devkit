# x86 专属头文件处理案例

> **做什么**：将 x86 专属头文件（`<immintrin.h>` / `<xmmintrin.h>` 等）用架构宏保护，鲲鹏侧按 `AVX_STRATEGY` 引入对应替代头文件。跳转到报告给出的源文件行号后，**先读取文件定位上下文**，再按本案例修改。

## 输入 / 输出契约

| 方向 | 项 | 说明 |
|------|----|------|
| 输入 | DevKit 报告条目 | `PortingCategory.ATTRIBUTE` + `modification_level=Rule` + 文件路径 + 行号 |
| 输入 | `AVX_STRATEGY` | 阶段 2 用户决策（`ksl` / `neon` / `disable`） |
| 输出 | 源码修改 | x86 侧保留，鲲鹏侧按策略引入 `<avx2ki.h>` 或 `<arm_neon.h>` |

## 常见 x86 专属头文件列表

| 头文件 | 说明 | 鲲鹏替代（`AVX_STRATEGY=ksl`） | 鲲鹏替代（`AVX_STRATEGY=neon`） |
|--------|------|----------|----------|
| `<immintrin.h>` | AVX/AVX2 intrinsics | 引入 `<avx2ki.h>`（KSL 兼容层） | 引入 `<arm_neon.h>` 并手写 NEON |
| `<emmintrin.h>` | SSE2 intrinsics | 引入 `<avx2ki.h>` | 引入 `<arm_neon.h>` 并手写 NEON |
| `<xmmintrin.h>` | SSE intrinsics | 引入 `<avx2ki.h>` | 引入 `<arm_neon.h>` 并手写 NEON |
| `<nmmintrin.h>` | SSE4.2 intrinsics（含 CRC32） | 引入 `<avx2ki.h>` | 引入 `<arm_neon.h>` 并手写 NEON |
| `<pmmintrin.h>` | SSE3 intrinsics（含 FTZ/DAZ） | 引入 `<avx2ki.h>` | 引入 `<arm_neon.h>` 并手写 NEON |
| `<smmintrin.h>` | SSE4.1 intrinsics | 引入 `<avx2ki.h>` | 引入 `<arm_neon.h>` 并手写 NEON |
| `<mmintrin.h>` | MMX intrinsics（`_mm_empty`、`_m_from_int64` 等 64 位操作） | 引入 `<avx2ki.h>` | 引入 `<arm_neon.h>` 并手写 NEON |
| `<tmmintrin.h>` | SSSE3 intrinsics（`_mm_hadd*` 等） | 引入 `<avx2ki.h>` | 引入 `<arm_neon.h>` 并手写 NEON |
| `<wmmintrin.h>` | AES NI / PCLMUL intrinsics（`_mm_aes*`、`_mm_clmulepi64_si128`） | 引入 `<avx2ki.h>` | 引入 `<arm_neon.h>` 并手写 NEON（需运行时确认 `HWCAP_AES`，见案例 3） |
| `<x86intrin.h>` | x86 聚合头（按 `__MMX__`/`__SSE__` 等宏引入上述全部头文件） | 引入 `<avx2ki.h>` | 引入 `<arm_neon.h>` 并手写 NEON |
| `<intrin.h>` | MSVC 内置函数聚合头（`__cpuid`、`_BitScanReverse` 等，非 SIMD 头） | 无直接替代，逐函数改写 | 无直接替代，逐函数改写 |
| `<cpuid.h>` | CPU 特性检测（x86 专属） | 无直接替代，需改用系统接口 | 无直接替代，需改用系统接口 |

## 修改案例

### 案例 1：单 include 包裹（典型）

```cpp
// 原始代码（直接引用了 x86 的 intrinsic 头文件）
#include <xmmintrin.h>

// 修改后（Rule 级别：必须用架构宏保护）
#if defined(__x86_64__) || defined(_M_X64)
#include <xmmintrin.h>
#elif defined(__aarch64__) && defined(USE_AVX2KI)   // AVX_STRATEGY=ksl
#include <avx2ki.h>   // KSL 提供的 x86 intrinsics 到鲲鹏 NEON 兼容层
#elif defined(__aarch64__)                           // AVX_STRATEGY=neon
#include <arm_neon.h> // ARM 原生 NEON intrinsics，需手写 NEON 等价实现
#endif
```

> **说明**：上方代码示例同时展示了两种策略的写法，实际执行时按 `AVX_STRATEGY` 取值二选一：
> - `AVX_STRATEGY=ksl`：鲲鹏侧引入 `<avx2ki.h>`，原有 `_mm*` 调用无需修改
> - `AVX_STRATEGY=neon`：鲲鹏侧引入 `<arm_neon.h>`，需将 `_mm*` 调用手动改写为 NEON `v*` intrinsics（详见 [intrinsics-migration.md](intrinsics-migration.md)）

### 案例 2：整个源文件整体保护（整个文件都是 x86 专属 SIMD）

```cpp
// 文件顶部整体保护，ARM 上跳过整个文件
#if defined(__x86_64__) || defined(_M_X64)

// ... 文件全部内容 ...

#endif  // __x86_64__
```

### 案例 3：`<cpuid.h>` 特性检测改写（`getauxval`）

```cpp
// 原始代码（x86：通过 CPUID 叶子位检测硬件特性）
#include <cpuid.h>

bool has_aes() {
    unsigned int eax, ebx, ecx, edx;
    return __get_cpuid(1, &eax, &ebx, &ecx, &edx) && (ecx & bit_AES);
}
bool has_sha2() {
    unsigned int eax, ebx, ecx, edx;
    return __get_cpuid_count(7, 0, &eax, &ebx, &ecx, &edx) && (ebx & bit_SHA);
}
// MSVC 等价写法：#include <intrin.h> 后调用 __cpuid(info, leaf)，改写方式相同

// 修改后（aarch64：内核经辅助向量公开特性位，用 getauxval 检查）
#if defined(__aarch64__)
#include <sys/auxv.h>
// 兜底：旧版 glibc 的 <bits/hwcap.h> 可能缺宏，按 Linux 标准位定义补齐
#ifndef HWCAP_AES
#define HWCAP_AES  (1UL << 3)   // ID_AA64ISAR0_EL1.AES == 0b0001
#endif
#ifndef HWCAP_SHA2
#define HWCAP_SHA2 (1UL << 6)   // ID_AA64ISAR0_EL1.SHA2 == 0b0001
#endif

bool has_aes() {
    return getauxval(AT_HWCAP) & HWCAP_AES;
}
bool has_sha2() {
    return getauxval(AT_HWCAP) & HWCAP_SHA2;
}
#endif
```

> **说明**：
> - `getauxval` 声明于 `<sys/auxv.h>`（glibc ≥ 2.16）；位宽超出 `AT_HWCAP` 的特性改查 `getauxval(AT_HWCAP2)`（如 `HWCAP2_I8MM`、`HWCAP2_BF16`）
> - 特性不存在时 `getauxval` 返回 0，按位与即为假，无需特判；检测通过后再调用 NEON crypto intrinsics（如 `vaeseq_u32`），避免在无 AES 硬件指令的处理器上触发 SIGILL
> - 用 `__get_cpuid_max`/`__cpuid` 做厂商/型号探测的代码同理：aarch64 上改读 `/proc/cpuinfo` 或 `getauxval(AT_HWCAP)`

## 执行流程

1. **定位**：使用文件读取工具跳转到 DevKit 报告中的行号
2. **确认头文件**：比对案例 1 表格，确认属于哪类头文件
3. **应用案例**：
   - 整文件都是 x86 SIMD → 案例 2
   - 局部 include → 案例 1，按 `AVX_STRATEGY` 二选一
4. **验证**：双架构编译通过（参考 [source-migration-scan.md](../source-migration-scan.md) 4.3 节）

## 失败处置

| 现象 | 处置 |
|------|------|
| 头文件不在案例 1 表格中 | 视为低频头文件，参考 `<cpuid.h>`/`<intrin.h>` 行处理：宏保护或删除、逐函数改写（`<cpuid.h>` 的 getauxval 改写见案例 3） |
| 鲲鹏侧编译报 `avx2ki.h: No such file` | 检查 4.2.0 是否成功安装 KSL；`AVX_STRATEGY=neon` 时移除 `USE_AVX2KI` 宏分支 |
| 鲲鹏侧编译报 `arm_neon.h` 缺失 | aarch64 工具链异常，重新安装 `gcc-aarch64-linux-gnu` 或检查 `-march=armv8-a` |
| x86 侧编译失败 | 检查 `__x86_64__` 宏分支是否完整保留原 include |
