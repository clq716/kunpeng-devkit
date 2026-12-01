# 迁移规则测试用例

> **用途**：每个目录对应一条（组）迁移规则，内含"迁移前"状态的 x86/MKL 源码夹具。将用例投入 cpp-kunpeng-migration skill 阶段 4 执行迁移，对照各用例头部标注的「验证点」核对迁移产出是否符合规则预期。
>
> **约定**：所有用例均为 x86/MKL 可编译代码（迁移前状态）；agent 迁移后应满足双架构编译（x86 分支保留 + aarch64 分支新实现）。

## 用例索引（规则 → 目录）

| 规则文件 | 用例目录 | 验证点 |
|---------|---------|--------|
| mkl-migration.md（API 兼容直换） | `mkl-blas-lapack-direct/` | `cblas_dgemm` 同名直换，仅切头文件与链接库，代码不动 |
| kml/headers-types.md + mkl-migration.md | `mkl-header-swap/` | `mkl_cblas.h`→`kblas.h` 单头直换；`mkl.h` 聚合头拆分 |
| kml/special-cases.md（MKL 内存族变形替换） | `mkl-proprietary-memory/` | `mkl_malloc` 参数顺序陷阱、`mkl_calloc`/`mkl_realloc` 三步组合、分配/释放成对替换 |
| kml/build-linking.md B.2.1（线程） | `mkl-proprietary-threads/` | `mkl_set_num_threads` 按库拆分为 `BlasSetNumThreads` 等 |
| kml/vml.md | `kml-vml/` | `vsAdd`/`vdMul`/`vsSin` 等 VML 短名直换 |
| kml/structural-rewrite/fft.md（案例一/二/三） | `kml-fft-c2c/`、`kml-fft-r2c-many/`、`kml-fft-c2r/` | Dfti 三步描述符 → `kml_fft_plan_*` 结构性重写；C2R 的 n/2+1 半谱缓冲 |
| kml/spblas.md | `kml-spblas/` | CSR 稀疏矩阵乘 MKL 命名 → `kml_dcsrmm`（注意参数顺序差异） |
| kml/structural-rewrite/iss-rci.md | `kml-iss-rci/` | RCI GMRES 循环 → `KmlSolverFixedPointSolve` 等一步接口 |
| kml/special-cases.md（LAPACKE） | `special-case-lapacke/` | `LAPACKE_sgetrf` → Fortran 接口 `sgetrf_`（下划线+指针参数） |
| inline-asm-migration.md | `inline-asm/` | `cpuid`/`rdtsc`/x87 栈式浮点 → getauxval/cntvct_el0/纯 C 改写 |
| intrinsics-migration.md | `intrinsics/` | AVX2 `_mm256_*` → NEON 两条 128 位；`movemask` 位收集 |
| x86-header-migration.md | `x86-header/` | `immintrin.h`/`cpuid.h` → `arm_neon.h`+`getauxval` |
| build-system-flags.md | `build-flags/` | CMake 的 `-march=native`/MKL 链接行 → 架构分支处理 |

## 使用方式

1. 将某目录（或全部）作为迁移输入源码，按 SKILL.md 阶段 1-6 执行（`MKL_STRATEGY=kml`、`AVX_STRATEGY=neon`）
2. 迁移完成后对照用例头部 `// 验证点` 注释逐条核对
3. 阶段 5 双架构编译必须通过；4.3.5 漏识别审计差集应为空
