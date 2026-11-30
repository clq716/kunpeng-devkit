# KML 迁移知识库导航

## 报告驱动加载原则

若 porting-advisor 报告已给出直换目标（replacement 非空），agent 直接按报告执行替换，**无需加载该函数族的库级知识文件**。仅在以下三种情况加载知识库：
1. 报告条目置空（replacement 为空）——按下方总映射表加载对应库级文件，依知识推理改写
2. 改构建/头文件/类型阶段——报告不含链接组合（链接选项无 quickfix），仍需 build-linking/headers-types
3. 按报告替换后编译失败——加载对应库级文件，并按本文「执行流程与失败处置」排查（符号级直换只换名字不改调用形态，形态问题如 LAPACKE 需转 Fortran 接口加下划线，须查改写手册）

在下方「迁移总映射表」按被迁移库/条目特征定位行，按「加载文件」列加载对应文件。

## 迁移总映射表

| 被迁移库 / 条目特征 | 规则类型 | KML 头文件 | 链接库 | 加载文件 |
|---|---|---|---|---|
| MKL-BLAS：cblas_*（原头 mkl_cblas.h） | 直换 | kblas.h | -lkblas | 直接按报告替换；构建见 [build-linking.md](./build-linking.md) B.1 |
| MKL-LAPACK：LAPACK_*（原头 mkl_lapack.h） | 直换 | klapack.h, kml_service.h | -lklapack_full -lkblas -lkservice | 直接按报告替换；构建见 [build-linking.md](./build-linking.md) B.1 |
| Intel 编译器数学库（icc-imf）/ LIBM / MATHLIB：math.h / mathimf.h | 直换 | km.h | -lkm | 直接按报告替换；`__powr8i4` 改名见 [special-cases.md](./special-cases.md) |
| MKL-SCALAPACK（原头 mkl_scalapack.h） | 直换+集群组合 | kscalapack.h, klapack.h, kml_service.h | -lkscalapack | 下方「特殊库映射说明」；完整组合见 [build-linking.md](./build-linking.md) B.1 |
| 大型部分特征值（MKL 无独立组件；ARPACK/FEAST 场景） | 结构性重写 | 官方文档未列明头文件名 | -lkes -lklapack_full -lkscalapack_full -lkservice -lkblas -lstdc++ | 下方「特殊库映射说明」 |
| MKL-VML：vsAdd/vsSin 等 v?*（原头 mkl_vml.h） | 直换；置空时小写化改名（vsSin→vssin） | kvml.h | -lkvml -lkm | [special-cases.md](./special-cases.md) |
| Intel SVML：__svml_* | 等宽直换；非等宽/无对应改写 | 编译器调用（无用户头文件） | 编译器自动链接 | [special-cases.md](./special-cases.md) |
| LAPACKE_*（KML 无 C 封装）、FFTW f77、mkl_* 专有扩展（内存族/set_num_threads/get_version_string/free_buffers）；非 MKL 库：fftw_*、FFTW_ 宏、cblas.h（OpenBLAS） | 置空改写 / 直换（报告不覆盖） | — | — | [special-cases.md](./special-cases.md) |
| MKL-VSL：vslNewStream/vdRng*（原头 mkl_vsl.h） | 结构性重写（接口模型不同） | kvsl.h（KML ≤23.0.x）/ krng.h（25.1.RC1+，以目标机 $KML_INCLUDE 实际为准） | -lkvsl | 下方「特殊库映射说明」 |
| MKL-CONV：vslConv*/vslCor*；Intel IPL/IPP：ippi.h 等 | 无对应 | — | — | 下方「特殊库映射说明」 |
| SPBLAS：mkl_?csrmv 等 NIST 接口、mkl_sparse_? 句柄族 | 参数模型改写 | 见加载文件 | 见加载文件 | [spblas.md](./spblas.md) |
| FFT：Dfti* 描述符键值对；PARDISO：pardiso/pardiso_64/cluster_sparse_solver；RCI 迭代求解器：dcg_init/dcg/dcg_get | 结构性重写 | 见加载文件 | 见加载文件 | [fft.md](./structural-rewrite/fft.md) / [pardiso.md](./structural-rewrite/pardiso.md) / [iss-rci.md](./structural-rewrite/iss-rci.md) |
| 开源求解器：PETSc/MUMPs/HYPRE | 适配层 | 见加载文件 | 见加载文件 | [adapters.md](./adapters.md) |
| mkl.h 聚合头、双架构宏隔离 | 头文件拆分 | — | — | [headers-types.md](./headers-types.md) |
| 构建链接：-lmkl_rt 换链接、CMake/Bazel/Make、线程变体目录 | 构建系统 | — | — | [build-linking.md](./build-linking.md) |

> 表中仅列主库名的行不能单独链接（否则 undefined reference）——集群直接法（SCADSS/SCAISS）完整组合 `-lkscasolver -lklapack_full -lkservice -lkblas -lstdc++`（GCC）；SCALAPACK 完整组合 `-lkscalapack -lklapack -lkservice -lkblas`；完整速查以 [build-linking.md](./build-linking.md) B.1 为准。

## 特殊库映射说明（SCALAPACK / VSL / CONV / IPL / EIGENSOLVER）

### MKL-SCALAPACK → KML_SCALAPACK：标准接口直换

函数名与开源 ScaLAPACK 一致（P?GETRF/P?POTRF/P?GEQRF/P?GELS 等已验证可用，另有 KSCALAPACKGetVersion），无结构性改写，按总映射表行换头文件与链接。

### MKL-VSL（随机数）→ KML_VSL：接口模型不同，需结构性重写

KML_VSL 不兼容 MKL VSL 接口：开发指南 KML_VSL 章节函数列表仅含 kml_vsl_* 系列（初始化/内存释放/设置 RNG 算法/设置种子/各分布生成），无 MKL 的 vslNewStream/vslFreeStream/vdRngUniform 等 VSLStreamStatePtr 模型符号。需改写：

> 头文件以目标机实际为准（`ls $KML_INCLUDE | grep -iE "vsl|rng"`）；库名恒为 `-lkvsl`，勿从头文件名推断链接名。

```cpp
// 迁移前（MKL）：vslNewStream(&stream, VSL_BRNG_MRG32K3A, seed); vdRngUniform(..., r[], n, a, b); vslDeleteStream(&stream);
// 迁移后（KML_VSL）：
#include "krng.h"                                            // 以目标机 $KML_INCLUDE 实际为准
VslPolicy *policy;
kml_vsl_init(&policy, LECUYER_CMRG, seed);                 // RNGtype 枚举：LECUYER_CMRG、WICHMANN_HILL 等
kml_vsl_runif(policy, BOX_MULLER, len, dst, min, max);     // 均匀分布；第二参数为 N01type 枚举（官方签名如此，均匀分布也须传）
kml_vsl_rnorm(policy, BOX_MULLER, len, dst, mean, sd);     // 正态分布（BOX_MULLER 等算法枚举）
kml_vsl_destroy(policy);
```

注意：MKL VSL 的卷积/相关（vslConv*/vslCor*）与数据拟合（样条 dfit*）在 KML_VSL 章节函数列表中亦无对应（见下节 CONV）。

### MKL-CONV 与 Intel IPL → 无对应

KML 无卷积/相关（CONV）组件，上述 vslConv*/vslCor* 与样条 dfit* 需自实现或走适配层；KML_IPL（-lkipl，依赖 -lklapack_full、-lkblas、-lm，多线程 -lkipl_omp）是插值库（离散数据拟合），与图像处理/卷积不同功能域，头文件名以安装包内实际头文件为准。

### KML_EIGENSOLVER：MKL 无独立对应组件

特征值求解库，求解大型对称/共轭矩阵部分特征值与特征向量，支持 MPI 多节点；链接组合见上表行（GCC），运行时依赖 libklapack_full.so 与 libkscalapack_full.so。MKL 常规特征值由 LAPACK ?syevx/?geev 等覆盖（KML_LAPACK 已含）；ARPACK 场景替换为 KML_EIGENSOLVER 属结构性重写，头文件名勿臆造（上表已注未列明）。

## 执行流程与失败处置

Agent 执行流程：

1. **识别定位**（本文迁移总映射表）：确认代码使用的数学库类型与目标 KML 子库
2. **按子库规则修改**：按总映射表「加载文件」列加载对应库级文件执行改写
3. **构建系统修改**（[build-linking.md](./build-linking.md)）：移除 -lmkl*/-lopenblas/-lfftw*，加入 KML 链接
4. **检查专有扩展**：`mkl_malloc`/`MKL_Complex` 等按报告置空条目的 description 与 KML 头文件原型核对（参数顺序陷阱、成员访问改写等线索见条目说明）
5. **验证**：双架构编译通过；数值结果与 x86 侧对比（容差内一致）

失败处置：

| 现象 | 处置 |
|------|------|
| undefined reference to cblas_* | 确认 -lkblas 及 -L 路径（BoostKit 默认 `lib/kblas/{omp,multi,...}` 子目录；HPCKit 为 lib/neon\|sve512\|sme，见 [build-linking.md](./build-linking.md) B.2） |
| 找不到 kblas.h/klapack.h | 检查 KML_ROOT（install-kml 导出，BoostKit 默认 /usr/local/kml）或 HPCKit KMLROOT 环境变量与 setvars.sh 是否加载 |
| KML_FFT 编译报 dims 类型错误 | 确认使用 kml_fft_iodim64（guru64）或 kml_fft_iodim（guru）匹配的 plan 接口 |
| SCADSS 链接失败 | 需 mpicc 编译且加 `-lkscasolver -lklapack_full -lkservice -lkblas -lstdc++`（GCC，完整组合见 [build-linking.md](./build-linking.md) B.1） |
| LAPACKE_* 未定义 | KML 不内置 LAPACKE，需按 [special-cases.md](./special-cases.md) 编译 Netlib LAPACKE 或改用 Fortran 接口（加下划线） |
| DftiCopyDescriptor/GetValue 无替代 | 删除相关逻辑或自行实现描述符复制/查询 |
| MUMPs 适配层结果异常 | 检查矩阵数据填充是否已移到初始化（dmumps_c）之前（[adapters.md](./adapters.md) 注意事项） |
| x86 侧编译报错 | 检查 __aarch64__ 宏隔离，x86 分支应保留原 MKL 链接 |
| VML 函数未定义 | 确认函数名已全部小写化（vsSin→vssin） |

## 出处文档清单

| 文档 | 覆盖规则 |
|------|---------|
| [headers-types.md](./headers-types.md) | mkl.h 聚合头按函数族拆分、MKL 类型映射、双架构宏隔离模板 |
| [build-linking.md](./build-linking.md) | 链接组合总表（B.1）、KML_RT 备选（B.1.1）、微架构/线程变体目录（B.2）、CMake/Bazel/Make 模板（B.3–B.5） |
| [spblas.md](./spblas.md) | SPBLAS 稀疏 API 参数模型改写 |
| [special-cases.md](./special-cases.md) | 报告置空条目变形替换（mkl_* 专有扩展/LAPACKE/SVML/VML 改名/FFTW Fortran）与非 MKL 库直换速查 |
| [adapters.md](./adapters.md) | PETSc/MUMPs/HYPRE → KML_SOLVER 适配层 |
| [structural-rewrite/](./structural-rewrite/fft.md)（fft / pardiso / iss-rci） | Dfti 描述符→kml_fft_plan、RCI→KML ISS、PARDISO→SCADSS 结构性重写手册 |

> 出处文档冲突时以《KML 开发指南》函数定义章节为准，迁移指南次之；头文件/库名以目标机 `$KML_INCLUDE`/`$KML_LIB` 实证为准（kvsl.h→krng.h 随版本改名、kml_service.h 与 -lkservice 命名不对称均有先例，见 B.1 警告）。
