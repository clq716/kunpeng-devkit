# 通用 ARM 适配案例库（G 系列）— 脱敏样例

| ID | 起始行 | 摘要 |
|----|--------|------|
| G-01 | 19 | x86 架构与指令集编译标志（`-march=ivybridge`、`-mavx2`/`-mfma`/`-mf16c`/`-msse3`/`-mcx16`）在 ARM GCC 报错 |
| G-02 | 102 | `char` 默认符号性差异（ARM 默认 `unsigned char`，边界值比较异常） |
| G-03 | 177 | x86 SSE/AVX Intrinsics 头文件与函数未声明（`<immintrin.h>`/`<emmintrin.h>`、`__m256i`/`_mm256_*`） |
| G-04 | 266 | x86 内联汇编指令（`bts`/`btr` 位操作、`rdtsc` 时间戳、`cpuid` 探测）在 ARM 编译失败 |
| G-05 | 411 | x86 浮点控制函数 `_mm_setcsr`/MXCSR 在 ARM 未声明 → ARM64 `FPCR` 寄存器替代 |
| G-06 | 500 | x86 专属 GCC 内建函数 `__builtin_ia32_*` 在 ARM 未声明 → 跨平台 `__builtin_*` 替代 |
| G-07 | 567 | `SYS_getdents` 系统调用在 aarch64 Linux 5.10+ 已移除 → 改为 `SYS_getdents64` |
| G-08 | 619 | x86/BSD 专属系统头文件（`<sys/sysctl.h>`、`<cpuid.h>`、`<sys/io.h>`）在 ARM Linux 不存在 |
| G-09 | 674 | 预编译 `.a`/`.so` 架构不匹配导致链接报 `file in wrong format` / `incompatible with aarch64` |
| G-10 | 744 | ARM64 原子操作地址未自然对齐触发运行时 `SIGBUS`（`Bus error`） |
| G-11 | 805 | ARM GCC 10+ `-Werror=class-memaccess`（`memcpy`/`memset` 操作非平凡 C++ 类对象报错） |

---

### G-01：x86 架构与指令集编译标志（`-march=ivybridge`、`-mavx2`/`-mfma`/`-mf16c`/`-msse3`/`-mcx16`）在 ARM GCC 报错

**错误现象：**
```
cc1plus: error: unknown value 'ivybridge' for '-march'
cc1plus: note: valid arguments are: armv8-a armv8.1-a armv8.2-a armv8.3-a armv8.4-a armv8.5-a armv8.6-a native
g++: error: unrecognized command-line option '-mavx2'
g++: error: unrecognized command-line option '-mfma'
g++: error: unrecognized command-line option '-mf16c'
g++: error: unrecognized command-line option '-msse3'
g++: error: unrecognized command-line option '-mcx16'
```

**根因分析：**
`-march=ivybridge`/`haswell`/`skylake` 与 `-mavx2`/`-mfma`/`-mf16c`/`-msse3`/`-mpopcnt`/`-mcx16`/`-mno-avx512f` 均为 x86 微架构或指令集扩展标志（其中 `-mcx16` 对应 x86 16 字节 CAS，ARM64 原生支持 128 位原子操作无需此标志），ARM64 GCC 无法识别并直接报错退出。此外，`-march=native` 虽在部分原生 ARM64 GCC 上可编译通过，但会绑定构建机具体微架构且在交叉编译下无效，双架构发布构建应显式指定 `-march=armv8-a` 或 `-march=armv8.2-a`。

**快速排查：**
```bash
grep -rnE -- "-march=(ivybridge|haswell|skylake|core2|native)|-m(avx|avx2|avx512|fma|f16c|sse|ssse|popcnt|cx16)" \
  .bazelrc CMakeLists.txt Makefile BUILD *.cmake 2>/dev/null
```

**修复方法一（Bazel `.bazelrc` 按平台隔离）：**

修改前（全局段含 x86 专属标志）：
```ini
build --copt=-march=ivybridge
build --copt=-mavx2
build --copt=-mfma
build --copt=-mf16c
build --copt=-mno-avx512f
```

修改后（拆入 `linux_x86` 与 `linux_aarch64` 专属配置段）：
```ini
# 跨平台公共配置
build --copt=-O2

# x86 特定配置
build:linux_x86 --cpu=k8
build:linux_x86 --copt=-march=ivybridge
build:linux_x86 --copt=-mavx2
build:linux_x86 --copt=-mfma
build:linux_x86 --copt=-mf16c
build:linux_x86 --copt=-mno-avx512f

# aarch64 特定配置
build:linux_aarch64 --cpu=aarch64
build:linux_aarch64 --copt=-march=armv8.2-a
```

**修复方法二（CMake `CMakeLists.txt` 按处理器架构条件化）：**

修改前（仅排除 Apple，未排除 ARM）：
```cmake
if (NOT APPLE)
    add_compile_options(-march=ivybridge -msse3 -mcx16)
endif()
```

修改后（区分 x86_64 与 aarch64）：
```cmake
if (CMAKE_SYSTEM_PROCESSOR MATCHES "aarch64|arm64|ARM64|armv8")
    add_compile_options(-march=armv8-a)
elseif (NOT APPLE)
    add_compile_options(-march=ivybridge -msse3 -mcx16)
endif()
```

**适用场景：**
Bazel、CMake、Makefile 等构建系统管理的 C/C++ 项目，在全局编译选项中配置了 x86 架构/指令集标志。

**验证方式：**
```bash
# Bazel 验证
bazel build //... --config=linux_aarch64

# 编译器选项单测验证
g++ -march=armv8-a -c <源文件>.cc -o /tmp/test_arch.o && file /tmp/test_arch.o
```

---

### G-02：`char` 默认符号性差异（ARM 默认 `unsigned char`，边界值比较行为异常）

**错误现象：**
```
# 编译期通常无报错（或仅报 comparison is always false/true due to limited range of data type）
# 运行时逻辑异常：例如 char c = static_cast<char>(0x80);
# x86_64 输出：int(c)=-128 is_neg=1
# aarch64 默认输出：int(c)=128 is_neg=0
```
常见表现为 `char` 变量与 `0`、`-1`、`EOF` 或 `>= 128` 字节值比较时，ARM 与 x86 走到不同分支，导致编解码、过滤、排序或循环终止条件异常。

**根因分析：**
C/C++ 标准未规定普通 `char` 的默认符号性：x86_64 Linux 上 GCC 默认 `char` 为有符号（`signed char`，范围 `-128~127`），而 aarch64 Linux 上 GCC 默认 `char` 为无符号（`unsigned char`，范围 `0~255`）。依赖 `char < 0` 或 `char == -1` 的代码迁移到 ARM 后会出现静默逻辑错误。

**快速排查：**
```bash
# 查找 char 与负数或 >=128 十六进制字面量的比较/赋值
grep -rnE "char\s+\w+\s*=\s*(-1|0x[89a-fA-F][0-9a-fA-F])|\(char\)\s*0x[89a-fA-F]" \
  --include="*.c" --include="*.cc" --include="*.cpp" --include="*.h" .
```

**修复方法一（构建系统全局添加 `-fsigned-char`，与 x86 行为对齐）：**

修改前（ARM 配置段未指定 `char` 符号性）：
```ini
# .bazelrc
build:linux_aarch64 --copt=-march=armv8.2-a
```

修改后（在 ARM 配置段统一追加 `-fsigned-char`）：
```ini
# .bazelrc
build:linux_aarch64 --copt=-march=armv8.2-a
build:linux_aarch64 --copt=-fsigned-char
build:linux_aarch64 --cxxopt=-fsigned-char
```

CMake 等效写法：
```cmake
if (CMAKE_SYSTEM_PROCESSOR MATCHES "aarch64|arm64|ARM64|armv8")
    add_compile_options(-fsigned-char)
endif()
```

**修复方法二（源码级根治：显式声明 `signed char` / `int8_t` / `uint8_t`）：**

修改前：
```cpp
char c = static_cast<char>(0x80);
if (c < 0) {
    // ARM 默认 unsigned char 时永远不进入此分支
}
```

修改后：
```cpp
int8_t c = static_cast<int8_t>(0x80);  // 或显式使用 signed char / uint8_t
if (c < 0) {
    // x86 与 ARM 行为完全一致
}
```

**适用场景：**
C/C++ 项目将 `char` 用于字节值判断、协议解析、EOF 比较（`char c = getchar()`）或字符数组排序/哈希计算。

**验证方式：**
```bash
# 对比添加 -fsigned-char 前后的运行行为
g++ -fsigned-char -o /tmp/test_char <测试文件>.cc && /tmp/test_char
# 或运行项目单元测试
bazel test //... --config=linux_aarch64
```

---

### G-03：x86 SSE/AVX Intrinsics 头文件与函数未声明（`<immintrin.h>`/`<emmintrin.h>`、`__m256i`/`_mm256_*`）

**错误现象：**
```
fatal error: immintrin.h: No such file or directory
    1 | #include <immintrin.h>
      |          ^~~~~~~~~~~~~
compilation terminated.
# 若隔离头文件后未隔离实现体，则继续报错：
error: '__m256i' was not declared in this scope
error: '_mm256_loadu_si256' was not declared in this scope
```

**根因分析：**
`<immintrin.h>`、`<emmintrin.h>`、`<smmintrin.h>`、`<tmmintrin.h>` 及 `__m128i`/`__m256i`/`_mm256_*` 是 x86 SSE/AVX 专属 SIMD Intrinsics 接口，aarch64 编译器不提供这些头文件与类型。必须通过架构宏将 x86 SIMD 代码与 ARM 路径隔离，并在 ARM 分支提供 NEON（`<arm_neon.h>`）、标量退化或鲲鹏 SIMD 兼容层实现。

**快速排查：**
```bash
grep -rnE "(immintrin|emmintrin|pmmintrin|smmintrin|tmmintrin|nmmintrin)\.h|__m(128|256|512)|_mm(256)?_" \
  --include="*.c" --include="*.cc" --include="*.cpp" --include="*.h" .
```

**修复方法一（通用双架构方案：架构宏隔离 + ARM NEON / 标量实现）：**

修改前（无条件引入 x86 AVX2 Intrinsics）：
```cpp
#include <immintrin.h>

void add_u8(const uint8_t* a, const uint8_t* b, uint8_t* out, size_t n) {
    size_t i = 0;
    for (; i + 32 <= n; i += 32) {
        __m256i va = _mm256_loadu_si256(reinterpret_cast<const __m256i*>(a + i));
        __m256i vb = _mm256_loadu_si256(reinterpret_cast<const __m256i*>(b + i));
        _mm256_storeu_si256(reinterpret_cast<__m256i*>(out + i), _mm256_add_epi8(va, vb));
    }
    for (; i < n; ++i) out[i] = static_cast<uint8_t>(a[i] + b[i]);
}
```

修改后（x86 保留 AVX2，ARM64 使用 NEON `<arm_neon.h>`，其他架构走标量）：
```cpp
#include <cstddef>
#include <cstdint>
#if defined(__x86_64__) || defined(_M_X64)
#include <immintrin.h>
#elif defined(__aarch64__)
#include <arm_neon.h>
#endif

void add_u8(const uint8_t* a, const uint8_t* b, uint8_t* out, size_t n) {
    size_t i = 0;
#if defined(__x86_64__) || defined(_M_X64)
    for (; i + 32 <= n; i += 32) {
        __m256i va = _mm256_loadu_si256(reinterpret_cast<const __m256i*>(a + i));
        __m256i vb = _mm256_loadu_si256(reinterpret_cast<const __m256i*>(b + i));
        _mm256_storeu_si256(reinterpret_cast<__m256i*>(out + i), _mm256_add_epi8(va, vb));
    }
#elif defined(__aarch64__)
    for (; i + 16 <= n; i += 16) {
        uint8x16_t va = vld1q_u8(a + i);
        uint8x16_t vb = vld1q_u8(b + i);
        vst1q_u8(out + i, vaddq_u8(va, vb));
    }
#endif
    for (; i < n; ++i) out[i] = static_cast<uint8_t>(a[i] + b[i]);
}
```

**修复方法二（鲲鹏环境使用 AVX 兼容层头文件，如 `avx2ki.h`）：**
若源码包含大量复杂 AVX2 Intrinsics 且环境已安装鲲鹏 SIMD 兼容库（如 KSL `avx2ki`），可在头文件处按架构切换并链接对应兼容库：
```cpp
#if defined(__aarch64__)
#include "avx2ki.h"
#else
#include <immintrin.h>
#endif
```

**适用场景：**
包含 SSE/AVX2 向量化加速的索引、编解码、图像/信号处理、哈希表或排序模块。

**验证方式：**
```bash
# 编译并运行单元校验，确认 ARM64 与 x86 计算结果一致
g++ -std=c++11 -march=armv8-a <源文件>.cc -o /tmp/test_simd && /tmp/test_simd
```

---

### G-04：x86 内联汇编指令（`bts`/`btr` 位操作、`rdtsc` 时间戳、`cpuid` 探测）在 ARM 编译失败

**错误现象：**
```
# 位操作汇编 bts/btr：
/tmp/ccXXXXXX.s: Assembler messages:
/tmp/ccXXXXXX.s:19: Error: unknown mnemonic `bts' -- `bts x1,[x0]'

# 时间戳汇编 rdtsc（使用了 x86 寄存器约束 =a / =d）：
error: impossible constraint in 'asm'
    __asm__ volatile("rdtsc" : "=a"(lo), "=d"(hi));

# CPU 特性探测 cpuid：
fatal error: cpuid.h: No such file or directory
# 或：error: invalid instruction mnemonic 'cpuid' / unknown register name 'eax' in asm
```

**根因分析：**
`bts`/`btr`/`bt`（位设置/清除/测试）、`rdtsc`（读时间戳计数器）和 `cpuid`（x86 CPU 特性探测）以及 `=a`/`=d` 寄存器约束均为 x86 专属，ARM64 汇编器与编译器均不识别。需按具体指令类别分别处理：位操作改为 ARM64 独占读写指令 `ldxr`/`orr`/`bic`/`stxr`（或 C++ `std::atomic`）；时间戳改为读取 ARM64 虚拟计数器寄存器 `cntvct_el0`；`cpuid` 用架构宏隔离并在 ARM 上返回保守默认值或改用 `getauxval(AT_HWCAP)`。

**快速排查：**
```bash
grep -rnE "(__asm__|asm\s+volatile).*(bts|btr|rdtsc|cpuid|mfence|lfence|sfence)|__cpuid\b" \
  --include="*.c" --include="*.cc" --include="*.cpp" --include="*.h" .
```

**修复方法一（位操作 `bts` → ARM64 `ldxr` + `orr` + `stxr`）：**

修改前：
```cpp
static inline void set_bit(int nr, uint64_t* addr) {
    asm volatile("bts %1,%0" : "+m"(*addr) : "Ir"(nr) : "memory");
}
```

修改后（使用编译器分配临时寄存器 `"=&r"`，避免硬编码寄存器冲突）：
```cpp
static inline void set_bit(int nr, uint64_t* addr) {
#if defined(__x86_64__) || defined(_M_X64)
    asm volatile("bts %1,%0" : "+m"(*addr) : "Ir"(nr) : "memory");
#elif defined(__aarch64__)
    uint64_t mask = 1ULL << nr;
    uint64_t tmp;
    uint32_t status;
    asm volatile(
        "1:\n"
        "ldxr %0, [%2]\n"
        "orr %0, %0, %3\n"
        "stxr %w1, %0, [%2]\n"
        "cbnz %w1, 1b\n"
        : "=&r"(tmp), "=&r"(status)
        : "r"(addr), "r"(mask)
        : "memory"
    );
#else
    *addr |= (1ULL << nr);
#endif
}
```

**修复方法二（时间戳 `rdtsc` → ARM64 `mrs cntvct_el0`）：**

修改前：
```cpp
inline uint64_t get_cpu_cycles() {
    uint32_t lo, hi;
    __asm__ volatile("rdtsc" : "=a"(lo), "=d"(hi));
    return (static_cast<uint64_t>(hi) << 32) | lo;
}
```

修改后：
```cpp
inline uint64_t get_cpu_cycles() {
#if defined(__x86_64__) || defined(_M_X64)
    uint32_t lo, hi;
    __asm__ volatile("rdtsc" : "=a"(lo), "=d"(hi));
    return (static_cast<uint64_t>(hi) << 32) | lo;
#elif defined(__aarch64__)
    uint64_t val;
    __asm__ volatile("mrs %0, cntvct_el0" : "=r"(val));
    return val;
#else
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return static_cast<uint64_t>(ts.tv_sec) * 1000000000ULL + ts.tv_nsec;
#endif
}
```

**修复方法三（`cpuid` CPU 特性探测隔离）：**

修改前：
```cpp
#include <cpuid.h>
void GetCpuInfo(CpuInfo* info) {
    unsigned int eax, ebx, ecx, edx;
    __cpuid(1, eax, ebx, ecx, edx);
    info->has_sse3 = (ecx >> 0) & 1;
    info->has_avx  = (ecx >> 28) & 1;
}
```

修改后：
```cpp
#if defined(__x86_64__) || defined(_M_X64)
#include <cpuid.h>
#endif

void GetCpuInfo(CpuInfo* info) {
#if defined(__x86_64__) || defined(_M_X64)
    unsigned int eax, ebx, ecx, edx;
    __cpuid(1, eax, ebx, ecx, edx);
    info->has_sse3 = (ecx >> 0) & 1;
    info->has_avx  = (ecx >> 28) & 1;
#else
    // aarch64 无 cpuid 与 SSE/AVX；若需检测 ARM 扩展特性可调用 getauxval(AT_HWCAP)
    info->has_sse3 = false;
    info->has_avx  = false;
#endif
}
```

**常用 x86 → ARM64 内联汇编指令对照：**

| x86 指令 | ARM64 替代 | 说明 |
|---|---|---|
| `bts`（位设置） | `ldxr` + `orr` + `stxr` | 原子置位（或直接用 `__atomic_fetch_or`） |
| `btr`（位清除） | `ldxr` + `bic` + `stxr` | 原子清零（或直接用 `__atomic_fetch_and`） |
| `bt`（位测试） | `ldr` + `lsr` + `and` | 读取指定位 |
| `rdtsc` | `mrs %0, cntvct_el0` | 读取虚拟计数器（注意频率通过 `cntfrq_el0` 获取） |
| `mfence`/`sfence`/`lfence` | `dmb sy`/`dmb st`/`dmb ld` | 内存屏障（优先用 `std::atomic_thread_fence`） |
| `pause` | `yield` | 自旋锁退让提示 |

**适用场景：**
包含手写 x86 位图操作、高精度计时、自旋锁或 CPU 特性探测的底层基础库、内存分配器与高性能引擎。

**验证方式：**
```bash
g++ -std=c++11 -march=armv8-a <测试文件>.cc -o /tmp/test_asm && /tmp/test_asm
# 确认 set_bit 置位结果正确、cntvct_el0 单调递增、GetCpuInfo 无报错
```

---

### G-05：x86 浮点控制函数 `_mm_setcsr`/MXCSR 在 ARM 未声明 → ARM64 `FPCR` 寄存器替代

**错误现象：**
```
fatal error: xmmintrin.h: No such file or directory
    1 | #include <xmmintrin.h>
      |          ^~~~~~~~~~~~~
# 若移除了头文件，继续报错：
error: '_mm_setcsr' was not declared in this scope
error: '_mm_getcsr' was not declared in this scope
error: '_MM_FLUSH_ZERO_ON' was not declared in this scope
```

**根因分析：**
`_mm_setcsr`/`_mm_getcsr` 是 x86 SSE 中读写 `MXCSR` 控制寄存器的函数，常用于开启非规格浮点数归零（FTZ/DAZ，掩码 `0x8040`）以避免非规格数引发性能骤降。ARM64 没有 `MXCSR`，对应的浮点控制寄存器是 `FPCR`（Floating-Point Control Register），通过 `mrs`/`msr fpcr` 指令读写，其中 Bit 24（`FZ`）控制 Flush-to-Zero。

**快速排查：**
```bash
grep -rnE "_mm_(set|get)csr|_MM_SET_FLUSH_ZERO_MODE|_MM_FLUSH_ZERO_ON|_MM_DENORMALS_ZERO_ON" \
  --include="*.c" --include="*.cc" --include="*.cpp" --include="*.h" .
```

**修复方法：**

修改前（仅支持 x86 `MXCSR`）：
```cpp
#include <xmmintrin.h>
#include <pmmintrin.h>

void SetDenormalState(bool on) {
    if (on) {
        _mm_setcsr(_mm_getcsr() | 0x8040);  // FTZ | DAZ
    } else {
        _mm_setcsr(_mm_getcsr() & ~0x8040);
    }
}
```

修改后（双架构兼容：ARM64 读写 `FPCR` Bit 24）：
```cpp
#if defined(__aarch64__)
#include <cstdint>

static inline uint64_t read_fpcr() {
    uint64_t fpcr;
    asm volatile("mrs %0, fpcr" : "=r"(fpcr));
    return fpcr;
}

static inline void write_fpcr(uint64_t fpcr) {
    asm volatile("msr fpcr, %0" : : "r"(fpcr));
}

void SetDenormalState(bool on) {
    uint64_t fpcr = read_fpcr();
    if (on) {
        fpcr |= (1ULL << 24);   // FZ: Flush-to-Zero（Bit 25 为 FP16 的 FZ16）
    } else {
        fpcr &= ~(1ULL << 24);
    }
    write_fpcr(fpcr);
}
#elif defined(__x86_64__) || defined(_M_X64)
#include <xmmintrin.h>
#include <pmmintrin.h>

void SetDenormalState(bool on) {
    if (on) {
        _mm_setcsr(_mm_getcsr() | 0x8040);
    } else {
        _mm_setcsr(_mm_getcsr() & ~0x8040);
    }
}
#else
void SetDenormalState(bool) {}
#endif
```

**适用场景：**
数值计算、推理引擎、音频/信号处理等需要配置浮点非规格数归零（FTZ/DAZ）的 C/C++ 模块。

**验证方式：**
```bash
# 在 ARM64 上编译并运行，校验 FPCR Bit 24 可正常置 1 与清 0
g++ -std=c++11 -march=armv8-a <测试文件>.cc -o /tmp/test_fpcr && /tmp/test_fpcr
```

---

### G-06：x86 专属 GCC 内建函数 `__builtin_ia32_*` 在 ARM 未声明 → 跨平台 `__builtin_*` 替代

**错误现象：**
```
error: '__builtin_ia32_bsrl' was not declared in this scope; did you mean '__builtin_cabsl'?
error: '__builtin_ia32_popcntdi2' was not declared in this scope
error: '__builtin_ia32_crc32qi' was not declared in this scope
```

**根因分析：**
`__builtin_ia32_*` 是 GCC/Clang 仅在 x86 目标下提供的架构专属内建函数（对应 `BSR`/`BSF`/`POPCNT`/`CRC32` 等指令），aarch64 编译器不定义此类符号。其中绝大多数位操作函数已有 GCC/Clang 跨平台内建函数（如 `__builtin_clz`、`__builtin_ctz`、`__builtin_popcountll`），ARM64 GCC 会自动生成高效的 `CLZ`/`RBIT`/`CNT+ADDV` 指令。

**快速排查：**
```bash
grep -rn "__builtin_ia32_" --include="*.c" --include="*.cc" --include="*.cpp" --include="*.h" .
```

**修复方法：**

修改前（硬编码 x86 内建函数）：
```cpp
#include <cstdint>

inline int bsr32(uint32_t x) {
    return __builtin_ia32_bsrl(x);
}

inline int popcnt64(uint64_t x) {
    return __builtin_ia32_popcntdi2(x);
}
```

修改后（改用跨架构 GCC 内建函数）：
```cpp
#include <cstdint>

inline int bsr32(uint32_t x) {
    // 注意：__builtin_clz(0) 为未定义行为，需确保 x != 0
    return x ? (31 - __builtin_clz(x)) : 0;
}

inline int popcnt64(uint64_t x) {
    // x86 与 aarch64 均由编译器映射到最优硬件指令
    return __builtin_popcountll(x);
}
```

**常见 `__builtin_ia32_*` → 跨平台 / ARM64 对照：**

| x86 内建函数 | 推荐替代 | 说明 |
|---|---|---|
| `__builtin_ia32_bsrl(x)` | `x ? (31 - __builtin_clz(x)) : 0` | 32 位最高有效位索引 |
| `__builtin_ia32_bsfl(x)` | `x ? __builtin_ctz(x) : 0` | 32 位最低有效位索引 |
| `__builtin_ia32_popcntdi2(x)` | `__builtin_popcountll(x)` | 64 位 1 比特计数 |
| `__builtin_ia32_crc32qi(c, v)` | `#include <arm_acle.h>` `__crc32b(c, v)` | 需 `-march=armv8-a+crc`（或查表法兜底） |

**适用场景：**
位图索引、压缩编解码、哈希校验与底层数据结构中直接调用 `__builtin_ia32_*` 的源码。

**验证方式：**
```bash
g++ -std=c++11 -march=armv8-a <测试文件>.cc -o /tmp/test_builtin && /tmp/test_builtin
# 验证如 bsr32(0x20)==5、popcnt64(0xF0F)==8
```

---

### G-07：`SYS_getdents` 系统调用在 aarch64 Linux 5.10+ 已移除 → 改为 `SYS_getdents64`

**错误现象：**
```
<文件>.cc:3:61: error: 'SYS_getdents' was not declared in this scope; did you mean 'SYS_getdents64'?
    3 | long f(int fd, void* buf, unsigned int sz) { return syscall(SYS_getdents, fd, buf, sz); }
      |                                                             ^~~~~~~~~~~~
```

**根因分析：**
aarch64 Linux 内核采用精简通用系统调用表（asm-generic），不再提供旧版 32 位兼容的 `SYS_getdents`（仅保留 `SYS_getdents64`）；而 x86_64 为历史兼容仍保留 `SYS_getdents`。因此直接通过 `syscall(SYS_getdents, ...)` 读目录的代码在 x86 正常，迁移至 ARM64（如 openEuler 22.03 内核 5.10）时编译失败。

**快速排查：**
```bash
grep -rn "SYS_getdents\b\|__NR_getdents\b" --include="*.c" --include="*.cc" --include="*.cpp" --include="*.h" .
```

**修复方法：**

修改前（无条件调用 `SYS_getdents`）：
```cpp
#include <unistd.h>
#include <sys/syscall.h>

long bytes = syscall(SYS_getdents, dir_fd, buffer_p, sizeof(buffer));
```

修改后（在 aarch64 或未定义 `SYS_getdents` 时切换 `SYS_getdents64`）：
```cpp
#include <unistd.h>
#include <sys/syscall.h>

#if defined(__aarch64__) || (!defined(SYS_getdents) && defined(SYS_getdents64))
    long bytes = syscall(SYS_getdents64, dir_fd, buffer_p, sizeof(buffer));
#else
    long bytes = syscall(SYS_getdents, dir_fd, buffer_p, sizeof(buffer));
#endif
```

> **结构体对齐注意**：`SYS_getdents64` 填充的是 `linux_dirent64`（含 `uint64_t d_ino`、`int64_t d_off`、`unsigned short d_reclen`、`unsigned char d_type`、`char d_name[]`），而 `SYS_getdents` 填充 `linux_dirent`（`d_type` 位于记录末尾）。若业务解析目录项结构体字段，需同步按 `linux_dirent64` 定义解析，或优先改用 POSIX 标准 `opendir()`/`readdir()`。

**适用场景：**
自行封装目录遍历、进程文件描述符枚举（遍历 `/proc/self/fd`）等直接调用 `syscall(SYS_getdents, ...)` 的基础工具库。

**验证方式：**
```bash
g++ -std=c++11 -march=armv8-a <测试文件>.cc -o /tmp/test_getdents && /tmp/test_getdents
# 验证对 /tmp 目录调用 SYS_getdents64 返回字节数 > 0
```

---

### G-08：x86/BSD 专属系统头文件（`<sys/sysctl.h>`、`<cpuid.h>`、`<sys/io.h>`）在 ARM Linux 不存在

**错误现象：**
```
fatal error: sys/sysctl.h: No such file or directory
fatal error: cpuid.h: No such file or directory
fatal error: sys/io.h: No such file or directory
```

**根因分析：**
- `<sys/sysctl.h>` 源于 BSD/macOS，Linux glibc 2.32+ 已彻底移除（openEuler 22.03 aarch64 无此头文件）；
- `<cpuid.h>` 是 GCC 为 x86 提供的 `cpuid` 扩展头文件，aarch64 不提供；
- `<sys/io.h>` 是 x86 端口 I/O（`inb`/`outb`）头文件，ARM 采用内存映射 I/O（MMIO），不存在此头文件。

**快速排查：**
```bash
grep -rnE "#\s*include\s*[<\"](sys/sysctl\.h|cpuid\.h|sys/io\.h)[>\"]" \
  --include="*.c" --include="*.cc" --include="*.cpp" --include="*.h" .
```

**修复方法：**

修改前（未区分平台直接包含）：
```cpp
#include <sys/sysctl.h>
#include <cpuid.h>
#include <sys/io.h>
```

修改后（按平台宏严格隔离，并在 Linux ARM 上使用标准替代接口）：
```cpp
// <sys/sysctl.h> 仅在 BSD/macOS 引入；Linux 上改用 /proc 或 sysconf()
#if defined(__APPLE__) || defined(__FreeBSD__)
#include <sys/sysctl.h>
#endif

// <cpuid.h> 与 <sys/io.h> 仅在 x86 平台引入
#if defined(__x86_64__) || defined(__i386__)
#include <cpuid.h>
#include <sys/io.h>
#endif
```

**适用场景：**
系统信息采集（CPU 核数/内存大小）、硬件探测、底层工具类在迁移到 ARM64 Linux（尤其是 glibc 2.32+ 系统）时触发头文件缺失。

**验证方式：**
```bash
# 确认无裸露的 x86/BSD 专属头文件引用
grep -rnE "sys/sysctl\.h|cpuid\.h|sys/io\.h" --include="*.cc" --include="*.cpp" --include="*.h" .
g++ -std=c++11 -march=armv8-a -c <源文件>.cc -o /tmp/test_hdr.o
```

---

### G-09：预编译 `.a`/`.so` 架构不匹配导致链接报 `file in wrong format` / `incompatible with aarch64`

**错误现象：**
```
/usr/bin/ld: i386:x86-64 architecture of input file `lib<库名>.a(<对象>.o)' is incompatible with aarch64 output
collect2: error: ld returned 1 exit status
# 或链接 x86 动态/静态库时：
/usr/bin/ld: ./lib/lib<库名>.a: error adding symbols: file in wrong format
collect2: error: ld returned 1 exit status
```

**根因分析：**
构建配置（`WORKSPACE`、`BUILD`、`CMakeLists.txt` 或第三方目录）仍引用了 x86_64 架构的预编译静态库（`.a`）或动态库（`.so`），ARM64 链接器检查 ELF 头中 `e_machine` 字段发现为 `x86-64` 而非 `ARM aarch64`，直接拒绝链接。

**快速排查：**
```bash
# 批量扫描仓库及依赖目录中残留的 x86-64 预编译库
find thirdparty deps lib -type f \( -name "*.a" -o -name "*.so*" \) 2>/dev/null | while read -r f; do
    info=$(file "$f")
    if echo "$info" | grep -q "x86-64"; then
        echo "[x86-64] $f"
    fi
done
```

**修复方法：**

修改前（Bazel `WORKSPACE` 拉取 x86 预编译包）：
```python
http_archive(
    name = "<dep>",
    urls = ["https://<artifact-repo>/<dep>-v1.2.3-linux-x86_64.tar.gz"],
    sha256 = "<x86-sha256>",
)
```

修改后（在 ARM 构建配置替换为 aarch64 预编译包并更新校验和，或改为源码编译）：
```python
http_archive(
    name = "<dep>",
    urls = ["https://<artifact-repo>/<dep>-v1.2.3-linux-aarch64.tar.gz"],
    sha256 = "<aarch64-sha256>",
)
```

若使用 `BUILD` 本地目录管理双架构预编译库，通过 `select()` 区分：
```python
cc_library(
    name = "<dep>",
    deps = select({
        "//platforms:is_aarch64": ["//thirdparty/<dep>/<dep>_arm:<dep>"],
        "//conditions:default": ["//thirdparty/<dep>/<dep>_x86:<dep>"],
    }),
)
```

**适用场景：**
所有引入第三方预编译 `.a`/`.so` 二进制包的项目迁移 ARM64 时。

**验证方式：**
```bash
# 检查替换后的静态库成员或动态库架构
ar p ./lib/lib<库名>.a $(ar t ./lib/lib<库名>.a | head -1) | file -
# 期望：ELF 64-bit LSB relocatable, ARM aarch64
file ./lib/lib<库名>.so
# 期望：ELF 64-bit LSB shared object, ARM aarch64
```

---

### G-10：ARM64 原子操作地址未自然对齐触发运行时 `SIGBUS`（`Bus error`）

**错误现象：**
```
Bus error (core dumped)
# 进程退出码为 135（128 + SIGBUS(7)）
```
编译与链接完全通过，但在 ARM64 运行时执行到含 `std::atomic` / `__atomic_*` 操作的对象（尤其是经由自定义 Arena/内存池/网络协议缓冲区强转构造的对象）时触发 `SIGBUS` 崩溃，而 x86_64 上正常运行。

**根因分析：**
ARM64 架构对原子独占访存指令（`ldaxr`/`stlxr`、`casal` 等）要求操作地址**严格自然对齐**（8 字节原子量必须 8 字节对齐，16 字节原子量必须 16 字节对齐），非对齐地址直接触发对齐异常 `SIGBUS`。x86_64 硬件容忍非对齐原子访问（仅损失性能），因此在 x86 上长期隐藏，迁移 ARM 后立即暴露。

**快速排查：**
```bash
# 排查使用自定义 Alloc（非对齐）结合 placement new 构造含 atomic 成员的对象
grep -rnE "new\s*\([^)]*\)" --include="*.cc" --include="*.cpp" . | grep -i "alloc\|buf\|raw"
# 若已产生 core dump，直接定位崩溃指令地址
gdb -batch -ex "bt" -ex "x/i \$pc" ./<可执行文件> core
```

**修复方法：**

修改前（自定义内存池未按对象对齐要求分配）：
```cpp
struct MyObj {
    std::atomic<uint64_t> counter{0};
};

void* buf = arena.Alloc(sizeof(MyObj));  // 仅按 1 字节 bump 分配，地址可能未 8 字节对齐
MyObj* obj = new (buf) MyObj();          // ARM64 上后续 fetch_add 触发 SIGBUS
```

修改后（显式按 `alignof(MyObj)` 对齐分配）：
```cpp
struct MyObj {
    std::atomic<uint64_t> counter{0};
};

void* buf = nullptr;
#if defined(__aarch64__)
    buf = arena.AllocAligned(sizeof(MyObj), alignof(MyObj));
#else
    buf = arena.Alloc(sizeof(MyObj));
#endif
if (buf != nullptr) {
    MyObj* obj = new (buf) MyObj();
}
```
（标准堆分配可直接使用 C++17 `std::aligned_alloc(alignof(MyObj), sizeof(MyObj))` 或 `posix_memalign(&buf, alignof(MyObj), sizeof(MyObj))`，无需额外区分架构。）

**适用场景：**
自定义内存分配器（Arena、Slab、对象池）或紧凑二进制协议缓冲区中使用 placement new / 指针强转构造含 `std::atomic` 成员的对象。

**验证方式：**
```bash
# 在 ARM64 上编译运行单测，确认退出码为 0 且无 Bus error
g++ -std=c++17 -O2 <测试文件>.cc -o /tmp/test_align && /tmp/test_align
```

---

### G-11：ARM GCC 10+ `-Werror=class-memaccess`（`memcpy`/`memset` 操作非平凡 C++ 类对象报错）

**错误现象：**
```
error: 'void* memcpy(void*, const void*, size_t)' writing to an object of type 'class Foo' with no trivial copy-assignment; use copy-assignment or copy-initialization instead [-Werror=class-memaccess]
    7 | void copy_foo(Foo& dst, const Foo& src) { std::memcpy(&dst, &src, sizeof(Foo)); }
      |                                                                              ^
# 或 memset 触发：
error: 'void* memset(void*, int, size_t)' clearing an object of type 'class Bar' with no trivial copy-assignment [-Werror=class-memaccess]
```

**根因分析：**
ARM 平台系统默认 GCC 版本通常较新（如 openEuler 22.03 自带 GCC 10.3.1），`-Wall` 默认开启 `-Wclass-memaccess` 检查：对含有自定义拷贝赋值运算符、虚函数或非平凡成员的 C++ 类对象调用 `memcpy`/`memset` 会报警告，配合项目 `-Werror` 升级为编译错误。x86 旧环境（GCC 4.9/7.x）无此检查。

**快速排查：**
```bash
grep -rnE "\b(std::)?(memcpy|memset|memmove)\s*\(" --include="*.cc" --include="*.cpp" --include="*.h" .
```

**修复方法一（推荐，源码级根治：改用拷贝赋值/构造）：**

修改前：
```cpp
void copy_foo(Foo& dst, const Foo& src) {
    std::memcpy(&dst, &src, sizeof(Foo));
}
```

修改后：
```cpp
void copy_foo(Foo& dst, const Foo& src) {
    dst = src;  // 或初始化未构造内存时使用：new (&dst) Foo(src);
}
```
若类因自定义了赋值运算符导致隐式拷贝构造被废弃/删除，同时显式补齐：
```cpp
class Foo {
public:
    Foo(const Foo&) = default;
    Foo& operator=(const Foo& other) { /* ... */ return *this; }
};
```

**修复方法二（第三方开源库不便改源码时，在 ARM 编译选项中局部抑制）：**

修改前（第三方库 `CMakeLists.txt` 开启 `-Werror`）：
```cmake
set(CMAKE_CXX_FLAGS "${CMAKE_CXX_FLAGS} -Wall -Werror")
```

修改后（仅在 ARM GCC 10+ 条件块补充抑制选项）：
```cmake
if (CMAKE_SYSTEM_PROCESSOR MATCHES "aarch64|arm64|ARM64|armv8")
    set(CMAKE_CXX_FLAGS "${CMAKE_CXX_FLAGS} -Wno-class-memaccess")
endif()
```

**适用场景：**
历史 C++ 业务代码或第三方开源库对非平凡类对象使用 `memcpy`/`memset`，在 ARM GCC 10+ 且开启 `-Wall -Werror` 时编译失败。

**验证方式：**
```bash
g++ -Wall -Werror=class-memaccess -c <源文件>.cc -o /tmp/test_memaccess.o
# 无 error 输出即验证通过
```

---
