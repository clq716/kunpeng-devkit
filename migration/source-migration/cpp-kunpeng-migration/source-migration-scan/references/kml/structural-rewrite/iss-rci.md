# 规则类型：结构性重写 —— RCI 迭代求解器（dcg → KML ISS）

---

## MKL 迭代求解器 → KML_SOLVER（接口名与参数均不同）

**可替换性**：KML_SOLVER（单机版 kml_iss.h）与 MKL RCI 接口名和参数不一致，且 MKL 的 `rci_request` 轮询模型需改为直接调用模型，需修改源码。

**接口映射**：

| MKL 接口 | KML 接口 |
|----------|----------|
| dcg_init | KmlIssCgInit?I |
| dcg | KmlIssCgSolve?I |
| dcg_get | KmlIssCgGet?I? |
| mkl_sparse_d_create_csr + mkl_sparse_destroy | 无对应：KML ISS 无矩阵句柄模型，CSR 三元组 (a, ja, ia) 直接传入 KmlIssCgInitDI；清理统一由 KmlIssCgCleanDI 承担（**注意**：mkl_sparse_destroy 是 MKL 通用稀疏句柄析构，在非 RCI CG 场景下无此映射，见 [spblas.md](../spblas.md)） |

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
void* handle;
int error = KmlIssCgInitDI(&handle, &n, a, ja, ia);          // 初始化
int nrhs = 1, ldx = n, ldb = n;
error = KmlIssCgSolveDI(&handle, &nrhs, x, &ldx, b, &ldb);   // 求解
int itercount, nd = 1;
error = KmlIssCgGetDII(&handle, ITERATION_COUNT, &itercount, nd); // 获取迭代次数
error = KmlIssCgCleanDI(&handle);                            // 清理
```

链接：`-lkiss`（单机迭代求解器）。

