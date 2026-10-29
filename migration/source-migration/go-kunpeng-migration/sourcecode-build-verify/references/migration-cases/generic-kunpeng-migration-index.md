# 通用 ARM 适配案例路由索引

> 本文件是通用 ARM 适配案例库的路由索引。从编译错误日志提取关键字，扫描下方「摘要」列匹配，定位案例 ID 后跳转到 [generic-kunpeng-migration-cases.md](generic-kunpeng-migration-cases.md) 查看完整修复方法。

| 案例 ID | 摘要 | 关键字 |
|---------|------|--------|
| GENERIC-01 | Go 汇编文件缺少 arm64 版本 | `asm: unknown instruction`, `build constraints exclude all Go files`, `*_amd64.s` |
| GENERIC-02 | CGO 代码中使用 x86 AVX intrinsics | `_mm256`, `_mm_`, `__m256`, `immintrin.h not found`, `undeclared` |
| GENERIC-03 | CGO 代码中使用 x86 内联汇编 | `__asm__`, `asm volatile`, `cpuid`, `rdtsc`, `mfence` |
| GENERIC-04 | build tags 缺少 arm64 分支 | `build constraints exclude all Go files`, `//go:build amd64` |
| GENERIC-05 | CGO 交叉编译缺少 C 交叉编译器 | `cgo: C compiler "aarch64-linux-gnu-gcc" not found`, `CGO_ENABLED` |
| GENERIC-06 | Go 汇编指令在 arm64 上语法不兼容 | `asm: bad assembly`, `asm: instruction doesn't use operand` |
| GENERIC-07 | vendor 预编译 .so 为 x86 架构 | `File in wrong format`, `cannot find -l`, `ELF` |
| GENERIC-08 | unsafe.Pointer 操作在 arm64 上行为不一致 | `invalid memory address`, `panic`, `unsafe` |
| GENERIC-09 | CGO 头文件引用 x86 专属头文件 | `immintrin.h`, `emmintrin.h`, `xmmintrin.h`, `cpuid.h` |
| GENERIC-10 | Go 模块依赖含 x86 汇编需提供 arm64 实现 | `unknown instruction`, `go: build constraints` |
