# 规则类型：结构性重写 —— PARDISO（phase 阶段 → KML SCADSS）

---

## MKL-PARDISO / PARDISO-cluster → KML_SCADSS（phase 阶段映射）

**可替换性**：PARDISO（单机）与 PARDISO-Cluster（MPI+OpenMP 混合）均可迁移到 SCADSS（kml_scadss.h）。SCADSS 提供两种调用风格：**对象式**（`KmlScadssInit/Analyze/Factorize/Solve` + `KmlScasolverMatrix` 矩阵对象，官方 26.1.RC1 迁移示例采用此风格）与**直调式**阶段函数（下表 phase 映射）。

**phase 映射规则**（`mtype=2` 为 SPD 实对称矩阵用 Spd 系列，`mtype=4` 为 HPD Hermitian 矩阵用 Hpd 系列；接口名后缀 D=双精度、Z=双精度复数、I=int32）：

| MKL 调用（phase 值） | SCADSS 接口 | 阶段 |
|---------------------|-------------|------|
| pardiso / cluster_sparse_solver, phase=11 | KmlScadssSpdAnalyzeDI / KmlScadssHpdAnalyzeZI | 分析（填充排序） |
| phase=22 | KmlScadssSpdFactorizeDI / KmlScadssHpdFactorizeZI | 数值分解 |
| phase=33 | KmlScadssSpdSolveDI / KmlScadssHpdSolveZI | 求解 |
| phase=-1 | KmlScadssSpdCleanDI / KmlScadssHpdCleanZI | 释放内存 |
| （phase=12/23/13 等组合） | 依次调用对应阶段函数 | 组合阶段拆分执行 |

**迁移示例**：

```cpp
// 迁移前（MKL PARDISO）
#include "mkl_pardiso.h"
int mtype = 2; void *pt[64]; int iparm[64];
pardisoinit(pt, &mtype, iparm);
int phase = 11;
pardiso(pt, &maxfct, &mnum, &mtype, &phase, &n, a, ia, ja, &perm, &nrhs, iparm, &msglvl, b, x, &error); // Analyze
phase = 22;
pardiso(pt, &maxfct, &mnum, &mtype, &phase, &n, a, ia, ja, &perm, &nrhs, iparm, &msglvl, b, x, &error); // Factorize
phase = 33;
pardiso(pt, &maxfct, &mnum, &mtype, &phase, &n, a, ia, ja, &perm, &nrhs, iparm, &msglvl, b, x, &error); // Solve
phase = -1;
pardiso(pt, &maxfct, &mnum, &mtype, &phase, &n, a, ia, ja, &perm, &nrhs, iparm, &msglvl, b, x, &error); // Release
```

```cpp
// 迁移后（KML SCADSS，官方 26.1.RC1 对象式接口要点）
#include "kml_scadss.h"
// A/B/X 均经 KmlScasolverMatrixCreate 创建为 KmlScasolverMatrix 对象：
//   A 用 KmlSolverMatrixStore 描述 CSR 三元组（ia/ja/a，format=KMLSS_MATRIX_STORE_CSR），
//   B（右端项）与 X（解）用列主序稠密存储；分片信息经 KmlScasolverMatrixOption 传入
KmlScasolverMatrix *A, *B, *X;
ierr = KmlScasolverMatrixCreate(&A, &storeA, &optA, &scaOptA);
ierr = KmlScasolverMatrixCreate(&B, &storeB, &optB, &scaOptB);
ierr = KmlScasolverMatrixCreate(&X, &storeX, &optX, &scaOptX);
KmlScadssSolver *solver;
ierr = KmlScadssInit(&solver, &opt, &scaOpt);                  // scaOpt.comm 设置 MPI 通信域
ierr = KmlScadssAnalyze(solver, A, &optAnalyze, &scaOptAnalyze);   // 对应 phase=11
ierr = KmlScadssFactorize(solver, A, &optFact, &scaOptFact);       // 对应 phase=22
ierr = KmlScadssSolve(solver, B, X, &optSolve, &scaOptSolve);      // 对应 phase=33
```

链接：`-lkscasolver -lkservice -lklapack_full -lkblas -lkm`。注意：SCADSS 依赖 MPI（mpicc 编译），即使单机场景。

---

# 可复制案例

## 案例：PARDISO phase 拆解（直调式风格）

迁移前代码见上方规则节迁移示例。除对象式接口外，SCADSS 亦提供**直调式阶段函数**（`mtype=2`（SPD）用 Spd 系列，`mtype=4`（HPD）用 Hpd 系列；组合 phase=12/23 依次调用对应阶段函数）：

```cpp
// 迁移后（KML SCADSS，Spd 系列）
#include "kml_scadss.h"
KmlScasolverTask* handle = NULL;
int ierr = KmlScadssSpdInitDI(&handle, n, a, ja, ia, MPI_COMM_WORLD); // Init（单机版可用 MPI_COMM_SELF）
ierr = KmlScadssSpdAnalyzeDI(&handle);      // phase=11
ierr = KmlScadssSpdFactorizeDI(&handle);    // phase=22
int nrhs = 1, ldx = n, ldb = n;
ierr = KmlScadssSpdSolveDI(&handle, nrhs, x, ldx, b, ldb); // phase=33
ierr = KmlScadssSpdCleanDI(&handle);        // phase=-1
```

链接：`mpicc ... -lkscasolver -lkservice -lklapack_full -lkblas -lkm`。**SCADSS 依赖 MPI（mpicc 编译），即使单机场景**。
