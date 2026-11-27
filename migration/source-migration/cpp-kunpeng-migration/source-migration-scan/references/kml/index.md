# KML 迁移知识库导航（按规则类型分级）

> 知识按规则类型分级组织，按需加载单个文件即可。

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
| 直换条目（replacement 非空） | cblas_*、vsAdd、__svml_* 等宽、mkl_cblas.h | 直接按报告替换 |
| 白名单置空条目特例 | LAPACKE_*（KML 无 C 封装）、__svml_* 非等宽/无对应、FFTW f77、mkl_malloc/mkl_calloc/mkl_realloc/mkl_free 内存族 | [special-cases.md](./special-cases.md) |
| 非 MKL 库直换（报告不覆盖） | fftw_*、FFTW_ 宏、cblas.h（OpenBLAS）、__powr8i4 | [special-cases.md](./special-cases.md) |
| SPBLAS 参数模型改写 | mkl_?csrmv 等 NIST 接口、mkl_sparse_? 句柄族 | [spblas.md](./spblas.md) |
| FFT 结构性重写 | Dfti* 描述符键值对 | [structural-rewrite/fft.md](./structural-rewrite/fft.md) |
| PARDISO 结构性重写 | pardiso/pardiso_64/cluster_sparse_solver | [structural-rewrite/pardiso.md](./structural-rewrite/pardiso.md) |
| RCI 迭代求解器重写 | dcg_init/dcg/dcg_get | [structural-rewrite/iss-rci.md](./structural-rewrite/iss-rci.md) |
| 开源求解器适配层 | PETSc/MUMPs/HYPRE | [adapters.md](./adapters.md) |
| mkl.h 拆分/双架构 | `#include "mkl.h"` 聚合头、双架构宏隔离 | [headers-types.md](./headers-types.md) |
| 构建链接 | -lmkl_rt 换链接、CMake/Bazel/Make、线程变体目录 | [build-linking.md](./build-linking.md) |
| 执行流程 | Agent 迁移步骤、失败处置 | [process.md](./process.md) |

## 迁移总映射表

| 被迁移数学库 | 原头文件 | KML 库 | KML 头文件 | 链接库 |
|-------------|---------|--------|-----------|--------|
| MKL-BLAS | mkl.h / mkl_cblas.h | KML_BLAS | kblas.h | -lkblas |
| MKL-LAPACK | mkl.h / mkl_lapack.h | KML_LAPACK | klapack.h, kml_service.h | -lklapack_full -lkblas -lkservice |
| MKL-VML | mkl.h / mkl_vml.h | KML_VML | kvml.h | -lkvml -lkm |
| Intel SVML | 编译器内部接口（无用户头文件） | KML_SVML | 编译器调用（无用户头文件） | 编译器自动链接 |
| MKL-SPBLAS | mkl.h / mkl_spblas.h | KML_SPBLAS | kspblas.h | -lkspblas |
| MKL-FFT | mkl.h / mkl_dfti.h | KML_FFT | kfft.h | -lkfft |
| MKL-SOLVER（迭代法） | mkl.h / mkl_rci.h | KML_SOLVER | kml_iss.h | -lksolver -lklapack_full -lkservice -lkblas -lstdc++ |
| MKL-PARDISO / PARDISO-cluster | mkl_pardiso.h / mkl_cluster_sparse_solver.h | KML_SOLVER（直接法） | kml_scadss.h | -lkscasolver |
| MKL-SCALAPACK | mkl.h / mkl_scalapack.h | KML_SCALAPACK | kscalapack.h, klapack.h, kml_service.h | -lkscalapack |
| MKL-VSL（随机数统计） | mkl.h / mkl_vsl.h | KML_VSL（接口模型不同，需重写） | kvsl.h（KML ≤23.0.x）/ krng.h（25.1.RC1+，以目标机 $KML_INCLUDE 实际为准） | -lkvsl（头文件曾改名，库名恒定，见下方 VSL 节） |
| MKL-CONV（vslConv*/vslCor* 卷积相关） | mkl.h / mkl_vsl.h | 无对应 | — | — |
| Intel IPL/IPP（图像处理） | ippi.h 等 | 无对应（KML_IPL 是插值库，非图像库） | — | — |
| 大型部分特征值（MKL 无独立组件；ARPACK/FEAST 场景） | 自研/第三方 | KML_EIGENSOLVER | 官方文档未列明头文件名 | -lkes -lklapack_full -lkscalapack_full -lkservice -lkblas -lstdc++ |
| icc-imf / LIBM / MATHLIB | math.h / mathimf.h | KML_MATH | km.h | -lkm |
| OpenBLAS | cblas.h | KML_BLAS | kblas.h | -lkblas |
| FFTW | fftw3.h | KML_FFT | kfft.h | -lkfft / -lkfftf |
| PETSc | petscksp.h | KML_SOLVER（迭代法） | kml_iss.h（单机）/ kml_scaiss.h（集群） | -lksolver / -lkscasolver |
| MUMPs | dmumps_c.h 等 | KML_SOLVER（直接法） | MUMPS_kp.h（适配层） | -lkscasolver |
| HYPRE | HYPRE.h | KML_SOLVER | HYPRE_kp.h（适配层） | -lkscasolver |

> **通用规则**：KML 与 OpenBLAS 均实现标准 CBLAS/LAPACK 接口，**标准接口函数签名完全相同，只需切换头文件与链接库**；非标准接口（VML/FFT/SOLVER）按下文各节规则替换。

## 补充映射说明（SCALAPACK / VSL / CONV / IPL / EIGENSOLVER）

### MKL-SCALAPACK → KML_SCALAPACK：标准接口直换

函数名与开源 ScaLAPACK 一致（已验证的优化/常用函数族：P?GETRF、P?POTRF、P?GEQRF、P?GELS 等，另有 KSCALAPACKGetVersion），无结构性改写，按上表行换头文件与链接即可。链接完整组合以开发指南为准：`-lkscalapack -lklapack -lkservice -lkblas`。

### MKL-VSL（随机数）→ KML_VSL：接口模型不同，需结构性重写

KML_VSL **不兼容 MKL VSL 接口**：开发指南 KML_VSL 章节函数列表仅含 kml_vsl_* 系列（初始化/内存释放/设置 RNG 算法/设置种子/各分布生成），无 MKL 的 vslNewStream/vslFreeStream/vdRngUniform 等 VSLStreamStatePtr 模型符号。需改写：

> **头文件随 KML 版本变化**：≤23.0.x 为 `kvsl.h`，25.1.RC1 起为 `krng.h`，以目标机实际为准（`ls $KML_INCLUDE | grep -iE "vsl|rng"`）；库名恒为 `-lkvsl`，勿从头文件名推断链接名。

```cpp
// 迁移前（MKL）：vslNewStream(&stream, VSL_BRNG_MRG32K3A, seed); vdRngUniform(..., r[], n, a, b); vslDeleteStream(&stream);
// 迁移后（KML_VSL）：
#include "krng.h"                                            // 25.1.RC1+；KML ≤23.0.x 为 "kvsl.h"，以目标机为准
VslPolicy *policy;
kml_vsl_init(&policy, LECUYER_CMRG, seed);                 // RNGtype 枚举：LECUYER_CMRG、WICHMANN_HILL 等
kml_vsl_runif(policy, BOX_MULLER, len, dst, min, max);     // 均匀分布；第二参数为 N01type 枚举（官方签名如此，均匀分布也须传）
kml_vsl_rnorm(policy, BOX_MULLER, len, dst, mean, sd);     // 正态分布（BOX_MULLER 等算法枚举）
kml_vsl_destroy(policy);
```

注意：MKL VSL 的卷积/相关（vslConv*/vslCor*）与数据拟合（样条 dfit*）在 KML_VSL 章节函数列表中亦无对应（见下节 CONV）。

### MKL-CONV 与 Intel IPL → 无对应

KML 无卷积/相关（CONV）组件，MKL 的 vslConv*/vslCor* 无对应，需自实现或走适配层；KML_IPL（-lkipl，依赖 -lklapack_full、-lkblas、-lm，多线程 -lkipl_omp）是插值库（离散数据拟合），与图像处理/卷积不同功能域，头文件名以安装包内实际头文件为准。

### KML_EIGENSOLVER：MKL 无独立对应组件

特征值求解库，求解大型对称/共轭矩阵部分特征值与特征向量，支持 MPI 多节点；链接组合见上表行（GCC），运行时依赖 libklapack_full.so 与 libkscalapack_full.so。MKL 常规特征值由 LAPACK ?syevx/?geev 等覆盖（KML_LAPACK 已含），按 ARPACK 场景评估替换时属结构性重写；头文件名勿臆造（上表已注未列明）。

## 推荐加载策略（按迁移阶段错峰加载）

| 阶段/场景 | 加载组合 | 成本 |
|---|---|---|
| ① 识别阶段 | 只加载本文——定位库与规则类型 | 3.1K |
| ② 规则阶段 | 仅当报告条目置空（replacement 为空）时按决策树加载 1 个库级文件；直换条目跳过本阶段 | 1.2K–6K |
| ③ 改代码阶段 | 涉及 mkl.h 聚合头拆分/双架构隔离时追加 headers-types | +1.6K |
| ④ 改构建阶段 | 追加 build-linking | +5.7K |
| ⑤ 失败处置（任何迁移失败/报错回溯） | 追加 process.md | +1.2K |
| 标准 BLAS/LAPACK/VML 迁移 | 报告直换条目零库级加载，仅 build-linking（涉 mkl.h 拆分 +headers-types，涉 LAPACKE/SVML 特例 +special-cases） | 6K–12K chars |
| SPBLAS 迁移（NIST/句柄） | spblas + headers-types（mkl.h）+ build-linking | ~13K |
| FFT/求解器结构性重写 | 对应 structural-rewrite 文件 + headers-types + build-linking | 10K–13K |
| LAPACKE 代码 | special-cases + build-linking（自编译 LAPACKE 涉及构建） | ~9K |
| 混合库代码（如 BLAS+FFT 同项目） | 对应的 2 个库级文件（按符号分别触发） | 按需累加 |

> 护栏：任何阶段累计 ≤ 22K chars（~7.5K tokens），对比原全量加载 48K 降低 54%+；单库场景通常 5K–12K 即可完成全流程。
