# x86 内联汇编处理案例

> **做什么**：将 x86 特定汇编指令改为 ARM aarch64 等价指令或跨平台替代方案（修改级别 `Suggestion_General`，建议非强制）。

## 输入 / 输出契约

| 方向 | 项 | 说明 |
|------|----|------|
| 输入 | DevKit 报告条目 | `PortingCategory.BUILTIN_ASSEMBLES` + 文件路径 + 行号 + x86 指令名 |
| 输出 | 源码修改 | x86 侧保留；aarch64 侧用 ARM 指令或 GCC 内置函数替代 |

## x86 汇编指令及 ARM 替代对照

| x86 汇编指令 | 用途 | ARM aarch64 替代 | 跨平台替代 |
| --- | --- | --- | --- |
| `MOV` | 数据传送 | `LDR`/`MOV`/`STR`（视操作数） | 直接使用 C 赋值语句 |
| `CPUID` | 读取 CPU 信息 | `mrs x0, MIDR_EL1` 读 CPU 型号 | `getauxval(AT_HWCAP)` |
| `XCHG` | 原子交换 | `SWP` / `LDXR`+`STXR` | `__atomic_exchange_n()` |
| `XGETBV` | 读取 XCR 寄存器 | `mrs %0, fpcr` 读浮点控制寄存器 | 条件编译禁用 |
| `rdtsc` | 读 CPU 时钟周期 | `mrs %0, cntvct_el0` | `clock_gettime(CLOCK_MONOTONIC)` |
| `mfence`/`sfence` | 内存屏障 | `dmb ish` / `dsb ish` | `__sync_synchronize()` |
| `lock xadd` | 原子加 | `ldadd` / `ldaddal` | `__atomic_fetch_add()` |
| `bsf`/`bsr` | 位扫描 | `rbit`+`clz` 组合 | `__builtin_ctz()` / `__builtin_clz()` |

## 修改模式

### 模式 1：CPUID（报告中 cpu_info.cc 出现）

```cpp
// 原始代码（x86 CPUID 用于检测 CPU 特性）
inline void RunCpuid(uint32_t eax, uint32_t ecx, uint32_t* abcd) {
    uint32_t ebx, edx;
#if defined(__x86_64__)
    __asm__("cpuid"
            : "=a"(abcd[0]), "=b"(ebx), "=c"(abcd[2]), "=d"(edx)
            : "0"(eax), "2"(ecx));
    abcd[1] = ebx;
    abcd[3] = edx;
#elif defined(__aarch64__)
    // aarch64 无 CPUID 指令，建议改用 getauxval(AT_HWCAP) 检测 CPU 特性
    abcd[0] = abcd[1] = abcd[2] = abcd[3] = 0;
#endif
}
```

### 模式 2：rdtsc 时钟周期读取

```cpp
// 示例：读取时钟周期（rdtsc）
inline uint64_t get_timestamp() {
#if defined(__x86_64__) || defined(_M_X64)
    uint32_t lo, hi;
    __asm__ volatile("rdtsc" : "=a"(lo), "=d"(hi));
    return ((uint64_t)hi << 32) | lo;
#elif defined(__aarch64__)
    uint64_t val;
    __asm__ volatile("mrs %0, cntvct_el0" : "=r"(val));
    return val;
#else
    // 通用 fallback：使用标准时钟
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (uint64_t)ts.tv_sec * 1000000000ULL + ts.tv_nsec;
#endif
}
```

### 模式 3：通用修改框架

```cpp
// 通用修改模式
#if defined(__x86_64__) || defined(_M_X64)
    // x86 实现（保留不变）
    __asm__ volatile("..." : ...);
#elif defined(__aarch64__)
    // aarch64 等价实现
    __asm__ volatile("..." : ...);
#else
    // 跨平台 fallback
#endif
```

### 模式 4：对照表其余指令最小片段（MOV / XCHG / mfence / sfence / lock xadd / bsf / bsr）

```cpp
// MOV：数据传送无需内联汇编，直接用 C 赋值语句
long dst = src;

// XCHG：原子交换 → GCC __atomic 内置（aarch64 下编译器自动生成 LSE swp 或 ldxr+stxr 循环）
long old = __atomic_exchange_n(&val, newv, __ATOMIC_SEQ_CST);
// 次选 aarch64 指令（ARMv8.1-A LSE）：swp 新值入 x0、旧值出 x1
__asm__ volatile("swp %1, %0, [%2]" : "=r"(old) : "r"(newv), "r"(&val) : "memory");

// mfence/sfence：全内存屏障 / 写内存屏障 → dmb ish / dsb ish
__asm__ volatile("dmb ish" ::: "memory");
// 跨平台替代：__atomic_thread_fence(__ATOMIC_SEQ_CST) 或 __sync_synchronize()

// lock xadd：原子读-改-写加 → __atomic_fetch_add（aarch64 下生成 ldaddal）
int prev = __atomic_fetch_add(&counter, 1, __ATOMIC_SEQ_CST);
// 次选 aarch64 LSE 指令（ARMv8.1-A）：ldaddal 返回旧值
__asm__ volatile("ldaddal %1, %0, [%2]" : "=r"(prev) : "r"(1), "r"(&counter) : "memory");

// bsf：最低置位位索引 → __builtin_ctz（aarch64 编译器生成 rbit+clz 组合）
int low  = __builtin_ctz(mask);
// bsr：最高置位位索引 → 31 - clz 组合（64 位用 63 - __builtin_clzll）
int high = 31 - __builtin_clz(mask);
```

> `swp`/`ldaddal` 为 ARMv8.1-A LSE 指令，需 `-march=armv8.1-a` 或更高；基线 ARMv8.0 上 GCC 会自动回退到 `ldxr`+`stxr` 循环，因此优先使用 `__atomic_*` 内置函数。

### 模式 5：x87 FPU 浮点指令（fld/fmul/fstp）

aarch64 上**没有 x87 FPU**（栈式浮点寄存器、80 位中间精度均无对应），不能像整数指令那样找单条等价指令，**必须改写为高级语言或 intrinsics**：

```cpp
// 原始代码：x87 标量乘法（fld/fmul/fstp，AT&T 语法，仅 x86 可用）
inline double x87_mul(double a, double b) {
    double r;
#if defined(__x86_64__)
    __asm__ volatile(
        "fldl  %1\n\t"    // 压栈：st(0) = a
        "fmull %2\n\t"    // st(0) = st(0) * b
        "fstpl %0\n\t"    // 结果存回 r 并出栈
        : "=m"(r)
        : "m"(a), "m"(b));
    return r;
#elif defined(__aarch64__)
    // 改写为高级语言，编译器生成 aarch64 标量浮点指令（fmul d0, d0, d1）
    return a * b;
#endif
}

// x87 累加循环（fldz/fld/fmul/fadd/fstp）改写为标量 double 循环
double dot(const double* a, const double* b, int n) {
    double acc = 0.0;
    for (int i = 0; i < n; i++) acc += a[i] * b[i];   // 编译器可自动向量化为 NEON float64x2_t（vfmaq_f64 / FMLA）
    return acc;
}
```

> 迁移要点：结果为 double 时，标量改写的舍入行为与 x87 存回 double 一致；若原代码依赖 x87 的 80 位中间精度（`long double`），aarch64 上需重新评估精度与性能差异。

## 优先策略

> **优先使用 GCC 内置函数替代内联汇编**：
> - `__builtin_popcount()` — 人口计数
> - `__builtin_ctz()` — 末尾零计数
> - `__builtin_clz()` — 前导零计数
> - `__atomic_*` 系列 — 原子操作
>
> 这些内置函数均支持 ARM64，编译器会自动选择最优指令，无需手动区分架构。

## 执行流程

1. **定位**：使用文件读取工具跳转到 DevKit 报告中的行号
2. **识别指令**：在 x86 汇编指令及 ARM 替代对照表中查找
3. **按优先级选择替代**：
   - 优先：GCC 内置函数（无需架构分支）
   - 次选：ARM 汇编指令（性能最优）
   - 最后：跨平台标准库函数（兼容性最好）
4. **架构宏隔离**：保留 x86 实现，aarch64 侧提供新实现
5. **验证**：双架构编译通过（参考 [source-migration-scan.md](../source-migration-scan.md) 4.3 节）

## 失败处置

| 现象 | 处置 |
|------|------|
| 指令不在案例对照表中 | 视为低频指令，参考模式 3 通用框架手动处理 |
| `__builtin_clzll(0)` 行为未定义 | 在调用前确保输入非零，或参考 `_BitScanReverse64` 案例先判断 |
| aarch64 `mrs` 指令权限异常 | 检查是否在内核态或 EL0；用户态可访问的寄存器有限 |
| 性能下降 | 内置函数已为编译器优化；如仍不满足，检查是否漏掉 `-O2/-O3` 编译选项 |
| aarch64 编译报 x87 指令不支持 | x87 FPU 在 aarch64 无对应，参考模式 5 改写为高级语言/intrinsics |
