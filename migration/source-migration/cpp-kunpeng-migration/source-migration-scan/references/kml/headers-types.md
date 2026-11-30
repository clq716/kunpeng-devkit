# 规则类型：头文件替换（mkl.h 聚合头拆分 / 双架构隔离）

> 单个头文件直换（mkl_cblas.h→kblas.h 等）报告 quickfix 已给；MKL_INT/MKL_Complex/服务函数参考报告条目 description，以 `$KML_INCLUDE` 下的 KML 头文件原型核对为准。本文仅覆盖 mkl.h 聚合头拆分（报告置空条目）与双架构隔离模板。

## 输入 / 输出契约

| 方向 | 项 | 说明 |
|------|----|------|
| 输入 | DevKit 报告 | `mkl.h` 置空条目、`MKL_INT`/`MKL_Complex8/16`/`MKL_Set_Num_Threads` 等类型/服务函数条目 |
| 输入 | 源码函数族扫描 | 按实际调用的函数前缀决定拆分后引入哪些 KML 头文件 |
| 输出 | 头文件修改 | A.1 多头拆分（**多引无碍、漏引必错**）+ A.2 `__aarch64__` 宏隔离双架构模板 |
| 验证 | 双架构编译通过 | x86 段保留 `mkl.h` 编译通过（确认改动未破坏原有构建），aarch64 段用 A.1 拆分头文件编译通过（确认头文件切换正确） |

## A.1 `mkl.h` 单头 → KML 多头拆分

`mkl.h` 是 MKL 的**聚合头**，一个 include 覆盖全部子库；**KML 无等价聚合头**，须按实际调用的函数族逐一引入对应头文件。迁移时先扫描源文件中实际使用的函数前缀，再按下表选择头文件，**多引无碍、漏引必错**。

| `mkl.h` 中调用的函数族 | 函数前缀示例 | KML 头文件 |
|----------------------|------------|-----------|
| CBLAS（Level1/2/3 及扩展） | `cblas_sgemm`、`cblas_daxpy` | `kblas.h` |
| LAPACK Fortran 接口 | `dgetrf_`、`dpotrf_` | `klapack.h` |
| VML | `vsSin`、`vdExp`（KML 侧改为小写 `vssin`、`vdexp`） | `kvml.h` |
| FFT（原 `Dfti*`） | `DftiCreateDescriptor`、`DftiComputeForward` | `kfft.h` |
| SPBLAS | `mkl_sparse_dcsrgemv` | `kspblas.h` |
| 直接法求解（原 `pardiso`） | `pardiso` | `kml_scadss.h` |
| 迭代求解器（原 `dcg*`） | `dcg_init`、`dcg` | `kml_iss.h` |
| MATH（原 `mathimf.h` 场景） | `sin`、`pow`（同名） | `km.h`（或标准 `math.h`） |

```cpp
// 迁移前（MKL 单聚合头）
#include "mkl.h"

// 迁移后（KML 按函数族多头拆分；本例使用了 BLAS/LAPACK/VML）
#include "kblas.h"     // cblas_*
#include "klapack.h"   // ?getrf_ 等 Fortran 接口
#include "kvml.h"      // v?*（VML）
```

## A.2 架构宏隔离双架构模板

保持 x86 侧 MKL 不动（最小侵入原则），仅 aarch64 分支切换 KML 头文件：

```cpp
// 迁移前
#include "mkl.h"

// 迁移后（双架构共存）
#if defined(__aarch64__)
#include "kblas.h"     // KML；按 A.1 按需追加 klapack.h / kvml.h / kfft.h 等
#else
#include "mkl.h"       // x86 保留 MKL
#endif
```

> 该模板须与 [build-linking.md](build-linking.md) B 类链接案例配合：aarch64 构建段同时替换链接选项，否则出现 undefined reference。
