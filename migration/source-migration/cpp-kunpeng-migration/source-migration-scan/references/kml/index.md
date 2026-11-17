# KML 迁移知识库导航（按规则类型分级）

> 知识按规则类型分级组织，规则与案例合并同类项，按需加载单个文件即可，避免全量加载占用上下文。

## 加载决策树

**报告驱动原则（先判报告，再查知识库）**：若 porting-advisor 报告已给出直换目标（replacement 非空），agent 直接按报告执行替换，**无需加载该函数族的库级知识文件**。仅在以下三种情况加载知识库：
1. 报告条目置空（replacement 为空）——按下方决策树加载对应库级文件，依知识推理改写
2. 改构建/头文件/类型阶段——报告不含链接组合（链接选项无 quickfix），仍需 build-linking/headers-types
3. 按报告替换后编译失败——加载对应库级文件与 process.md 排查（符号级直换可能漏上下文，如 C 调用 Fortran 接口的下划线约定）

其余流程：

1. 先看下方 §总映射表 定位用户代码使用的库与目标 KML 子库
2. 按规则类型加载对应文件（每个文件含规则表 + 可复制 before/after 案例）：

| 规则类型 | 触发特征 | 加载文件 |
|---|---|---|
| 导航/识别 | 确定库与规则类型 | 本文 |
| 直换条目（replacement 非空） | cblas_*、vsAdd、__svml_* 等宽、mkl_cblas.h | 报告已给 quickfix，无需加载知识文件 |
| 白名单置空条目特例 | LAPACKE_*（KML 无 C 封装）、__svml_* 非等宽/无对应、FFTW f77 | [special-cases.md](./special-cases.md) |
| 非 MKL 库直换（报告不覆盖） | fftw_*、FFTW_ 宏、cblas.h（OpenBLAS）、__powr8i4 | [special-cases.md](./special-cases.md) |
| SPBLAS 参数模型改写 | mkl_?csrmv 等 NIST 接口、mkl_sparse_? 句柄族 | [spblas.md](./spblas.md) |
| FFT 结构性重写 | Dfti* 描述符键值对 | [structural-rewrite/fft.md](./structural-rewrite/fft.md) |
| PARDISO 结构性重写 | pardiso/pardiso_64/cluster_sparse_solver | [structural-rewrite/pardiso.md](./structural-rewrite/pardiso.md) |
| RCI 迭代求解器重写 | dcg_init/dcg/dcg_get | [structural-rewrite/iss-rci.md](./structural-rewrite/iss-rci.md) |
| 开源求解器适配层 | PETSc/MUMPs/HYPRE | [adapters.md](./adapters.md) |
| mkl.h 拆分/双架构 | `#include "mkl.h"` 聚合头、双架构宏隔离 | [headers-types.md](./headers-types.md) |
| 构建链接 | -lmkl_rt 换链接、CMake/Bazel/Make、线程变体目录 | [build-linking.md](./build-linking.md) |
| 执行流程 | Agent 迁移步骤、失败处置 | [process.md](./process.md) |

## 总映射表与 MKL 识别

## 迁移总映射表

| 被迁移数学库 | 原头文件 | KML 库 | KML 头文件 | 迁移难度 | 链接库 |
|-------------|---------|--------|-----------|---------|--------|
| MKL-BLAS | mkl.h / mkl_cblas.h | KML_BLAS | kblas.h | ★ 直接替换（接口完全一致） | -lkblas |
| MKL-LAPACK | mkl.h / mkl_lapack.h | KML_LAPACK | klapack.h, kservice.h | ★ 直接替换（Fortran 接口一致） | -lklapack_full -lkblas -lkservice |
| MKL-VML | mkl.h / mkl_vml.h | KML_VML | kvml.h | ★☆ 仅函数名大小写差异 | -lkm |
| Intel SVML | 编译器内部接口（无用户头文件） | KML_SVML | 编译器调用（无用户头文件） | ★☆ 换编译器自动向量化，源码通常无需改动 | 编译器自动链接 |
| MKL-SPBLAS | mkl.h / mkl_spblas.h | KML_SPBLAS | kspblas.h | ★★ 函数名映射，参数模型需核对 | -lkspblas |
| MKL-FFT | mkl.h / mkl_dfti.h | KML_FFT | kfft.h | ★★★ 接口模型不同，需重写 plan 构建 | -lkfft |
| MKL-SOLVER（迭代法） | mkl.h / mkl_rci.h | KML_SOLVER | kml_iss.h | ★★★ 接口名与参数均不同 | -lkiss |
| MKL-PARDISO / PARDISO-cluster | mkl_pardiso.h / mkl_cluster_sparse_solver.h | KML_SOLVER（直接法） | kml_scadss.h | ★★ phase 参数映射为分阶段函数 | -lkscasolver |
| MKL-SCALAPACK | mkl.h / mkl_scalapack.h | KML_SCALAPACK | kscalapack.h, klapack.h, kservice.h | ★ 直接替换 | -lkscalapack |
| icc-imf / LIBM / MATHLIB | math.h / mathimf.h | KML_MATH | km.h | ★ 直接替换（同名函数） | -lkm |
| OpenBLAS | cblas.h | KML_BLAS | kblas.h | ★ 直接替换（标准 CBLAS 接口） | -lkblas |
| FFTW | fftw3.h | KML_FFT | kfft.h | ★☆ 前缀全局替换 or 适配层零改动 | -lkfft / -lkfftf |
| PETSc | petscksp.h | KML_SOLVER（迭代法） | kml_iss.h（单机）/ kml_scaiss.h（集群） | ★★★ 接口不同；集群版推荐适配层 | -lkiss / -lkscasolver |
| MUMPs | dmumps_c.h 等 | KML_SOLVER（直接法） | MUMPS_kp.h（适配层） | ★☆ 适配层（改 1 行 include） | -lkscasolver |
| HYPRE | HYPRE.h | KML_SOLVER | HYPRE_kp.h（适配层） | ★☆ 适配层（改 include） | -lkscasolver |

> **通用规则**：KML 与 OpenBLAS 均实现标准 CBLAS/LAPACK 接口，**标准接口函数签名完全相同，只需切换头文件与链接库**；非标准接口（VML/FFT/SOLVER）按下文各节规则替换。

## 推荐加载策略（按迁移阶段错峰加载）

### 需要同时加载多个库级文件的场景

| 场景 | 加载组合 | 成本 |
|---|---|---|
| 标准 BLAS/LAPACK/VML 迁移 | 报告直换条目零库级加载，仅 build-linking（涉 mkl.h 拆分 +headers-types，涉 LAPACKE/SVML 特例 +special-cases） | 6K–12K chars |
| SPBLAS 迁移（NIST/句柄） | spblas + headers-types（mkl.h）+ build-linking | ~13K |
| FFT/求解器结构性重写 | 对应 structural-rewrite 文件 + headers-types + build-linking | 10K–13K |
| LAPACKE 代码 | special-cases + build-linking（自编译 LAPACKE 涉及构建） | ~9K |
| 混合库代码（如 BLAS+FFT 同项目） | 对应的 2 个库级文件（按符号分别触发） | 按需累加 |
| 任何迁移失败/报错回溯 | 追加 process.md | +1.2K |

### 分阶段加载顺序（避免一次性加载）

1. **识别阶段**：只加载本文（3.1K）——定位库与规则类型
2. **规则阶段**：仅当报告条目置空（replacement 为空）时，按决策树加载 1 个库级文件（1.2K–6K）；报告直换条目（replacement 非空）跳过本阶段，直接执行替换
3. **改代码阶段**：涉及 mkl.h 聚合头拆分/双架构隔离时追加 headers-types（+1.6K）
4. **改构建阶段**：追加 build-linking（+5.7K）
5. **失败处置**：追加 process.md（+1.2K）

> 护栏：任何阶段累计 ≤ 22K chars（~7.5K tokens），对比原全量加载 48K 降低 54%+；单库场景通常 5K–12K 即可完成全流程。
