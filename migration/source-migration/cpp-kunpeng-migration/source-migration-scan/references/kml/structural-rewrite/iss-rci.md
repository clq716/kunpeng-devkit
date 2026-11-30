# 规则类型：结构性重写 —— RCI（Reverse Communication Interface，反向通信接口）迭代求解器（dcg → KML ISS）

---

## MKL 迭代求解器 → KML_SOLVER（接口名与参数均不同）

**可替换性**：KML_SOLVER（单机版 kml_iss.h）与 MKL RCI 接口名和参数不一致，且 MKL 的 `rci_request` 轮询模型需改为直接调用模型，需修改源码。

接口映射：

| MKL 接口 | KML 接口 |
|----------|----------|
| dcg_init | KmlIssCgInit?I |
| dcg | KmlIssCgSolve?I |
| dcg_get | KmlIssCgGet?I? |
| mkl_sparse_d_create_csr + mkl_sparse_destroy | 无对应：KML ISS 无矩阵句柄模型，CSR 三元组 (a, ja, ia) 直接传入 KmlIssCgInitDI；清理统一由 KmlIssCgCleanDI 承担（注意：mkl_sparse_destroy 是 MKL 通用稀疏句柄析构，在非 RCI CG 场景下无此映射，见 [spblas.md](../spblas.md)） |
| dcgmres_init / dcgmres / dcgmres_get / dcgmrfs | 单机版无对应：KML ISS 仅提供 CG 与 GCR 两个算法族，GMRES/BiCGStab 仅集群版 SCAISS 提供，见下节 |

**迁移示例**：

```cpp
// 迁移前（MKL RCI CG）
#include "mkl_rci.h"
#include "mkl_spblas.h"
const MKL_INT n = 8;
MKL_INT rci_request, ipar[128]; double dpar[128], tmp[4*8];
sparse_matrix_t csrA;
mkl_sparse_d_create_csr(&csrA, SPARSE_INDEX_BASE_ONE, n, n, ia, ia+1, ja, a);
dcg_init(&n, solution, rhs, &rci_request, ipar, dpar, tmp);
dcg(&n, solution, rhs, &rci_request, ipar, dpar, tmp);
MKL_INT itercount;
dcg_get(&n, solution, rhs, &rci_request, ipar, dpar, tmp, &itercount);
mkl_sparse_destroy(csrA);
```

```cpp
// 迁移后（KML ISS）
#include "kml_iss.h"
int n = 8;
KmlSolverTask *handle = NULL;
int error = KmlIssCgInitDI(&handle, n, a, ja, ia);           // 初始化（n 按值传）
int nrhs = 1, ldx = n, ldb = n;
error = KmlIssCgSolveDI(&handle, nrhs, x, ldx, b, ldb);     // 求解（nb/ldx/ldb 按值传）
int itercount, nd = 1;
error = KmlIssCgGetDII(&handle, KMLSS_ITERATION_COUNT, &itercount, nd); // 获取迭代次数
error = KmlIssCgCleanDI(&handle);                            // 清理
```

链接：`gcc ... -lksolver -lklapack_full -lkservice -lkblas -lstdc++`（单机迭代求解器，库名为 libksolver，无 libkiss）。

## MKL RCI GMRES（dcgmres/dcgmrfs）→ KML：单机版无对应，集群版 SCAISS 才有

**可替换性**：KML 单机版迭代求解器（kml_iss.h）官方「函数定义（单机版）」仅含 CG（KmlIssCg*）与 GCR（KmlIssGcr*）两个算法族，不存在 KmlIssGmres* / KmlIssBicgstab* 单机接口（22.0.0～26.1.RC1 各版开发指南均无此接口），不可凭命名规律臆造 `KmlIssGmresInitDI` 等符号。GMRES 于 24.0.RC2 才纳入 KML_SOLVER，且仅以集群版 SCAISS（kml_scaiss.h、`KmlScasolverTask *` 句柄、-lkscasolver）提供；BiCGStab 同样仅集群版。单机非对称矩阵可改用 GCR（官方定位即「求解大型非对称稀疏线性方程组的 Krylov 子空间方法」，接口形态与上节 CG 完全同构：KmlIssGcrInitDI 的 n 按值传，其余结论可对照上节逐条平移）。

接口映射：

| MKL 接口 | KML 接口 |
|----------|----------|
| dcgmres_init / dcgmres / dcgmres_get | 单机版无对应。集群 MPI 代码完整调用序列见下方迁移示例（SetDII/SetDID 可设参数：KMLSS_THRESHOLD、KMLSS_MAX_ITERATION_COUNT、KMLSS_ORTHOGONALIZATION_TYPE=KMLSS_GS/KMLSS_MGS、KMLSS_RESTART_PARAM） |
| dcgmrfs（RCI 迭代精化） | 无对应 |
| （MKL RCI 本身无 BiCGStab；源码若来自 PETSc 等第三方 BiCGStab） | 仅集群版：KmlScaissBicgstabInitStripesDI → KmlScaissBicgstabSetDII/SetDID（KMLSS_PRECONDITIONER_TYPE=KMLSS_BJACOBI 等）→ KmlScaissBicgstabPcSetDII（KMLSS_NUM_BLOCKS、KMLSS_BLOCK_METHOD=KMLSS_ILU）→ KmlScaissBicgstabAnalyzeDI → KmlScaissBicgstabFactorizeDI → KmlScaissBicgstabSolveDxDI → KmlScaissBicgstabGetDII(KMLSS_ITERATION_COUNT)/KmlScaissBicgstabGetDID(KMLSS_TOLERANCE) → KmlScaissBicgstabCleanDI |

**迁移示例**（FGMRES → 集群版 GMRES，需 MPI 化，属结构性重写）：

```cpp
// 迁移前（MKL RCI FGMRES）
#include "mkl_rci.h"
const MKL_INT n = 8;
MKL_INT rci_request, ipar[128];
double dpar[128], tmp[/* 按 MKL 文档 */];
double rhs[8], solution[8];
dcgmres_init(&n, solution, rhs, &rci_request, ipar, dpar, tmp);
while (rci_request != 0) {                       // RCI 轮询：矩阵向量乘等由用户在循环内完成
    dcgmres(&n, solution, rhs, &rci_request, ipar, dpar, tmp);
}
```

```cpp
// 迁移后（KML 集群版 SCAISS GMRES；仅集群 MPI 场景可用）
#include "kml_scaiss.h"
MPI_Init(NULL, NULL);
int size, rank;
MPI_Comm_size(MPI_COMM_WORLD, &size);
MPI_Comm_rank(MPI_COMM_WORLD, &rank);
int mat_size = 8;
int n = mat_size / size, n_beg = n * rank;       // 按进程行分条，ia 需行偏移归零（见官方示例）
const double *a_holder = &a[ia[n_beg]]; const int *ja_holder = &ja[ia[n_beg]]; const int *ia_holder = &ia[n_beg];
KmlScasolverTask *handle;
int error = KmlScaissGmresInitStripesDI(&handle, mat_size, 1, &n, &n_beg, &a_holder, &ja_holder, &ia_holder, MPI_COMM_WORLD);
double eps = 1e-4;
error = KmlScaissGmresSetDID(&handle, KMLSS_THRESHOLD, &eps, 1);
int max_iters = 2000;
error = KmlScaissGmresSetDII(&handle, KMLSS_MAX_ITERATION_COUNT, &max_iters, 1);
error = KmlScaissGmresAnalyzeDI(&handle);
error = KmlScaissGmresFactorizeDI(&handle);
int nrhs = 1, ldx = n, ldb = n;
error = KmlScaissGmresSolveDxDI(&handle, nrhs, &x[n_beg], ldx, &b[n_beg], ldb); // 求解接口名带 Dx
error = KmlScaissGmresCleanDI(&handle);
```

注意点：
- 集群版句柄类型为 `KmlScasolverTask **`（非单机版 `KmlSolverTask **`），头文件 kml_scaiss.h；
- InitStripesDI 中 mat_size、分条数按值传，`&n`、`&n_beg` 与三个 CSR holder 均按址传；
- 求解接口名为 `SolveDxDI`（非 `SolveDI`）；23.0.0 时期 BiCGStab 求解接口名尚为 SolveDI，24.0.RC1 起文档示例为 SolveDxDI；
- 枚举一律带 KMLSS_ 前缀（KMLSS_THRESHOLD/KMLSS_MAX_ITERATION_COUNT/KMLSS_ITERATION_COUNT/KMLSS_TOLERANCE/KMLSS_PRECONDITIONER_TYPE/KMLSS_BJACOBI/KMLSS_ILU/KMLSS_ORTHOGONALIZATION_TYPE/KMLSS_RESTART_PARAM 等）。

链接：集群版 `-lkscasolver -lklapack_full -lkservice -lkblas -lstdc++`（GCC，见 [build-linking.md](../build-linking.md) 与开发指南「使用方式」）。

