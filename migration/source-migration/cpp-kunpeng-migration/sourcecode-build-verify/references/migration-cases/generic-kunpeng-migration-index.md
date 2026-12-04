# 通用 ARM 适配路由索引

## G 系列案例索引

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
