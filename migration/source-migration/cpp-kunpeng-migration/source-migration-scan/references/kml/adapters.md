# 规则类型：适配层 —— PETSc / MUMPs / HYPRE → KML_SOLVER

---

## PETSc → KML_SOLVER（单机/集群）

### 单机版（kml_iss.h）

**可替换性**：KML_SOLVER 单机版仅支持单节点多线程，无法替代 PETSc 多节点功能。

| PETSc 接口 | KML_SOLVER 接口 |
|-----------|----------------|
| KSPCreate + KSPSetOperators | KmlIssCgInitDI |
| KSPSolve | KmlIssCgSolveDI |
| KSPGetIterationNumber | KmlIssCgGetDII |
| KSPDestroy | KmlIssCgCleanDI |

```cpp
// 迁移前
#include "petscksp.h"
KSP ksp;
ierr = KSPCreate(PETSC_COMM_WORLD, &ksp);
ierr = KSPSetOperators(ksp, A, A);
ierr = KSPSolve(ksp, b, x);
PetscInt its;
ierr = KSPGetIterationNumber(ksp, &its);
ierr = KSPDestroy(&ksp);
// 迁移后
#include "kml_iss.h"
KmlSolverTask *handle = NULL;
int n = 8, ia[9], ja[17];
double a[17], b[8], x[8];
int error = KmlIssCgInitDI(&handle, n, a, ja, ia);
int nrhs = 1, ldx = n, ldb = n;
error = KmlIssCgSolveDI(&handle, nrhs, x, ldx, b, ldb);
int itercount, nd = 1;
error = KmlIssCgGetDII(&handle, KMLSS_ITERATION_COUNT, &itercount, nd);
error = KmlIssCgCleanDI(&handle);
```

### 集群版（kml_scaiss.h，推荐适配层）

**直接迁移**：KML_SCASOLVER 支持多节点多进程多线程。接口映射见下方代码；另 KSPGetIterationNumber/ResidualNorm→KmlScaissCgGetDII/GetDID。

```cpp
// 迁移后（集群版直接迁移）
#include "kml_scaiss.h"
int n = 8, nstripes = 1, stripeWidth[1] = {n}, stripeRow[1] = {0};
int ia[9], ja[26];
double a[26], b[8], x[8];
KmlScasolverTask *handle;
const double *a_holder = a;
const int *ja_holder = ja;
const int *ia_holder = ia;
int err = KmlScaissCgInitStripesDI(&handle, n, nstripes, stripeWidth, stripeRow,
                                   &a_holder, &ja_holder, &ia_holder, MPI_COMM_WORLD);
double eps = 1e-4;
err = KmlScaissCgSetDID(&handle, KMLSS_THRESHOLD, &eps, 1);           // KSPSetTolerances
int max_iters = 2000;
err = KmlScaissCgSetDII(&handle, KMLSS_MAX_ITERATION_COUNT, &max_iters, 1);
int nb = 1, ldx = n, ldb = n;
err = KmlScaissCgSolveDI(&handle, nb, x, ldx, b, ldb);
err = KmlScaissCgCleanDI(&handle);
```

**注意**：`KmlScaissCgInitStripesDI` 的 `a/ja/ia` 参数为二级指针（`const double * const *` 等），须传入指针变量的地址（如上 `&a_holder`），不能直接传数组名。

**适配层迁移（不改源码）**：将 `#include "petscksp.h"` 改为 `#include "petscksp_kp.h"`；`MatCreateMPIAIJWithArrays` 与 `VecCreateMPIWithArray` 第二参数位置新增 `ilower`（当前进程矩阵首行全局下标）。重新编译（适配层场景 KML 库链统一为 `-lkscasolver -lkservice -lklapack_full -lkblas -lkm -lm`，下文 MUMPs/HYPRE 命令中该链相同）：

```bash
mpicc program.c -lpetsc -lkscasolver -lkservice -lklapack_full -lkblas -lkm -lm
```

已适配接口：PetscInitialize/Finalize、MatCreateMPIAIJWithArrays、VecCreateMPIWithArray、KSPCreate/SetOperators/SetType/SetTolerances/SetUp/Solve、KSPGetIterationNumber/ResidualNorm/GetPC、PCSetType、KSPDestroy、VecDestroy、MatDestroy、VecGetArray。

---

## MUMPs → KML_SOLVER（适配层，改 1 行 include）

**可替换性**：KML_SCASOLVER 可替代 MUMPs 多节点功能（多节点多进程多线程支持见上文 PETSc 集群版）。已实现 double 类型接口，JOB 参数支持 -1、-2、1、2、3、6；支持一般矩阵、对称正定矩阵和一般对称矩阵。

**迁移步骤**：

1. 将 `#include "dmumps_c.h"` 改为 `#include "MUMPS_kp.h"`
2. 加载 HPCKit 环境变量后编译生成适配层动态库：

```bash
mpicc dmumps_kunpeng.c -o libdmumps.so -lkscasolver --shared -fPIC
```

3. 重新编译应用：

```bash
mpicc program.c -ldmumps -lkscasolver -lkservice -lklapack_full -lkblas -lkm -lm
```

**注意**：MUMPs 原生初始化在传入 A 矩阵之前（`id.job = JOB_INIT; dmumps_c(&id);` 后再填 id.n/nnz/irn/jcn/a/rhs），KML 适配层要求**先填充矩阵数据再调用初始化**，迁移时需调整代码顺序（把矩阵赋值块移到 `dmumps_c(&id)` 初始化之前）。其余调用（`id.job = 6` 求解、`JOB_END` 结束）保持不变。

---

## HYPRE → KML_SOLVER（适配层）

**迁移步骤**：将 `#include "HYPRE.h"` 改为 `#include "HYPRE_kp.h"`，去除其余 HYPRE 相关头文件；若使用 ILU/BoomerAMG 预条件子，需去除其创建与设置接口（HYPRE_ILUCreate、HYPRE_BoomerAMGCreate 等）。

```bash
mpicc program.c -I /PATH_TO_KML_INCLUDE -L /PATH_TO_KML_ADAPTER -lHYPRE \
  -L /PATH_TO_KSCASOLVER -lkscasolver -lkservice -lklapack_full \
  -L /PATH_TO_KBLAS -lkblas -L /PATH_TO_KM -lkm -lm
```

已适配接口：HYPRE_Init/Finalize、IJMatrix/IJVector 系列、ParCSRBiCGSTAB/ParCSRGMRES 系列（Create/SetTol/SetMaxIter/Setup/Solve/GetNumIterations/GetFinalRelativeResidualNorm/Destroy/SetPrecond）、IJMatrixDestroy/IJVectorDestroy。

---
