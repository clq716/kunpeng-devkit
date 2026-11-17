# 规则类型：SPBLAS 参数模型改写

---

## MKL-SPBLAS → KML_SPBLAS（函数名映射，参数模型需核对）

**可替换性**：KML_SPBLAS 接口与 MKL-SPBLAS 参数和函数名不一致，需修改部分源码。官方迁移步骤三类修改点：函数名（按下表映射）、函数入参（部分接口 MKL 指针传参 → KML 数值传参，如 csrmv）、声明变量（`MKL_INT` → `KML_INT`、`char transa` → `kml_sparse_operation_t` 枚举）。

**Level1 接口映射**：

| MKL 接口 | KML 对应接口 | 数据类型 | 描述 |
|----------|-------------|---------|------|
| cblas_?axpyi | kml_sparse_?axpyi | s，d，c，z | 稀疏向量缩放加和 |
| cblas_?doti | kml_sparse_?doti | s，d | 稀疏向量点积 |
| cblas_?dotci | kml_sparse_?dotci_sub | c，z | 共轭稀疏向量点积 |
| cblas_?dotui | kml_sparse_?dotui_sub | c，z | 复数稀疏向量点积 |
| cblas_?gthr | kml_sparse_?gthr | s，d，c，z | full-storage → compressed |
| cblas_?gthrz | kml_sparse_?gthrz | s，d，c，z | gather 并清零 |
| cblas_?roti | kml_sparse_?roti | s，d | 平面旋转 |
| cblas_?sctr | kml_sparse_?sctr | s，d，c，z | compressed → full-storage |

**Level2/3 接口映射**：

| MKL 接口 | KML 对应接口 | 描述 |
|----------|-------------|------|
| mkl_?csrgemv | kml_sparse_?csrgemv | CSR 矩阵×向量 |
| mkl_?csrsymv | kml_sparse_?csrsymv | CSR 对称矩阵×向量 |
| mkl_cspblas_?csrgemv | kml_csparse_?csrgemv | CSR 矩阵×向量（cspblas 命名） |
| mkl_cspblas_?csrsymv | kml_csparse_?csrsymv | CSR 对称矩阵×向量（cspblas 命名） |
| mkl_?csrmv | kml_sparse_?csrmv | CSR 矩阵×向量 |
| mkl_?csrsv | kml_sparse_?csrsv | CSR 三角方程求解 |
| mkl_?csrmm | kml_sparse_?csrmm | CSR 矩阵×矩阵 |
| mkl_?csradd | kml_sparse_?csradd | 两个 CSR 矩阵求和 |
| mkl_?csrmultcsr | kml_sparse_?csrmultcsr | CSR 矩阵乘积（3-arrays CSR） |
| mkl_?csrmultd | kml_sparse_?csrmultd | CSR 矩阵乘积（dense 输出） |

**迁移步骤**：头文件 `mkl_spblas.h` → `kspblas.h`；函数名按上表替换；入参/类型按官方 SPBLAS 迁移章节逐接口核对（指针→数值、枚举、`KML_INT`，官方 csrmv 示例见本文下方 NIST 案例）；链接 `-lkspblas`。

> **inspector-executor 句柄式 API**（`mkl_sparse_?_create_csr`/`_mv`/`_mm`/`_spmm`/`_optimize`/`_destroy` 等）为结构性改写，映射表与完整 before/after 案例见本文下方 inspector-executor 案例。

---

# 可复制案例

## 案例：稀疏矩阵 API 替换（SPBLAS）

覆盖两代 MKL 稀疏接口：传统 NIST 风格（函数名映射，参数模型需核对）与 **inspector-executor 句柄式**（需结构性改写）。

链接：`-lkspblas`；头文件：`kspblas.h`。

### 案例一：NIST 风格接口（函数名映射 + 参数模型核对）

函数名按本文上方映射表替换，但不可盲改：官方迁移步骤明确三类修改点——函数名、函数入参（部分接口 MKL 指针传参 → KML 数值传参）、声明变量（`MKL_INT` → `KML_INT`、`char transa` → `kml_sparse_operation_t` 枚举）。各接口具体签名以《鲲鹏数学库开发指南》为准。

官方 csrmv before/after 示例（HPCKit 26.1.RC1 迁移指南）：

```c
// 迁移前（MKL）
#include "mkl_spblas.h"
char transa = 'N';
MKL_INT m = 4, k = 4;
float alpha = 0.5, beta = 1.2;
char *matdescra = "G00F";  // 一般矩阵，基 1 索引
/* val/indx/pntrb/pntre/x/y 数组初始化同迁移后 */
mkl_scsrmv(&transa, &m, &k, &alpha, matdescra, val, indx, pntrb, pntre, x, &beta, y);
```

```c
// 迁移后（KML）
#include "kspblas.h"
kml_sparse_operation_t opt = KML_SPARSE_OPERATION_NON_TRANSPOSE;
KML_INT m = 4, k = 4;
float alpha = 0.5, beta = 1.2;
char *matdescra = "G00F";  // 一般矩阵，基 1 索引
/* val/indx/pntrb/pntre/x/y 数组同迁移前 */
kml_sparse_status_t status = kml_sparse_scsrmv(opt, m, k, alpha, matdescra, val, indx, pntrb, pntre, x, beta, y);
```

差异要点：标量/维度由指针传参改为数值传参；`transa` 改为 `kml_sparse_operation_t` 枚举；`MKL_INT` 改为 `KML_INT`；返回 `kml_sparse_status_t`。

映射规则：`mkl_?csrmv → kml_sparse_?csrmv`、`mkl_?csrgemv → kml_sparse_?csrgemv`、`cblas_?doti → kml_sparse_?doti`（csrsymv/csrsv/csrmm/csradd/csrmultcsr/csrmultd/gthr/sctr 同理，均需按官方 SPBLAS 迁移章节核对参数模型）。

### 案例二：inspector-executor 句柄式 API（结构性改写）

MKL inspector-executor 为**两阶段句柄模型**（create → hint/optimize → execute → destroy）；KML SPBLAS 为 **NIST 直接式**（无句柄，三元组直接传参）。无法逐函数替换，需按下表整体改写。

#### 接口映射表

| MKL inspector-executor | KML 对应 | 改法 |
|------------------------|----------|------|
| `mkl_sparse_?_create_csr` / `mkl_sparse_?_create_coo` | 无对应 | **删除**。CSR 三元组 (val, indx, pntrb) 直接传入计算函数；COO 需先自行转 CSR |
| `mkl_sparse_set_mv_hint` / `mkl_sparse_set_sv_hint` | 无对应 | **删除**。无预分析阶段 |
| `mkl_sparse_optimize` | 无对应 | **删除**。KML 内部自行调度 |
| `mkl_sparse_?_mv` | `kml_sparse_?csrgemv` | 稠密×向量；注意 alpha/beta/转置差异（见下） |
| `mkl_sparse_?_mm` | `kml_sparse_?csrmm` | 稠密矩阵积 |
| `mkl_sparse_?_add` | `kml_sparse_?csradd` | 稀疏+稀疏 |
| `mkl_sparse_?_spmm` / `mkl_sparse_?_sp2m` | `kml_sparse_?csrmultcsr` | 稀疏×稀疏 |
| `mkl_sparse_?_csr_mv` / `mkl_sparse_?_csr_mm`（4.0 beta 风格） | 同上 | 函数名走 NIST 映射，参数模型核对见本文 NIST 案例 |
| `mkl_sparse_order` / `mkl_sparse_copy` / `mkl_sparse_convert_csr` / `mkl_sparse_export_csr` | 无对应 | 删除调用或自行实现（索引排序/格式转换/拷贝） |
| `mkl_sparse_destroy` | 无对应 | **删除**。无句柄需释放；注意与 RCI CG 场景的区分（见 [iss-rci.md](structural-rewrite/iss-rci.md)） |

#### 完整案例：CSR 矩阵×向量

```c
// 迁移前（MKL inspector-executor）
#include "mkl.h"                    // 或 mkl_spblas.h
sparse_matrix_t A;
MKL_INT nrows = 8000, ncols = 8000;
double alpha = 1.5, beta = 0.25;

// 阶段1：创建句柄（CSR 四数组：rows_start, rows_end, col_indx, values）
mkl_sparse_d_create_csr(&A, SPARSE_INDEX_BASE_ZERO,
                        nrows, ncols, ia, ia + 1, ja, values);
// 阶段2：优化提示 + 预分析
mkl_sparse_set_mv_hint(A, SPARSE_OPERATION_NON_TRANSPOSE, 1);
mkl_sparse_optimize(A);
// 阶段3：执行 y := alpha*A*x + beta*y
struct matrix_descr descr;         // 默认一般矩阵
descr.type = SPARSE_MATRIX_TYPE_GENERAL;
mkl_sparse_d_mv(SPARSE_OPERATION_NON_TRANSPOSE, alpha, A, descr, x, beta, y);
// 阶段4：释放
mkl_sparse_destroy(A);
```

```c
// 迁移后（KML SPBLAS，NIST 直接式）
#include "kspblas.h"
#include "kblas.h"                  // cblas_dscal/daxpy 用于 alpha/beta 补偿
KML_INT nrows = 8000, ncols = 8000;  // KML 无 KML_INT 宏时用 int
double alpha = 1.5, beta = 0.25;
char transa = 'N';                   // 'N'/'T' 对应 NON_TRANSPOSE/TRANSPOSE
double *ywork = malloc(nrows * sizeof(double));

// 无 create/hint/optimize 阶段，直接计算 ywork := A*x
kml_sparse_dcsrgemv(&transa, &nrows, values, ja, ia, x, ywork);
// 手动补偿 alpha/beta：y := alpha*ywork + beta*y
cblas_dscal(nrows, beta, y, 1);
cblas_daxpy(nrows, alpha, ywork, 1, y, 1);
free(ywork);
// 无 destroy 阶段
```

链接命令：`gcc ... -lkspblas -lkblas`（dscal/daxpy 来自 KML_BLAS）。

#### 迁移注意点

1. **alpha/beta 消失**：`mkl_sparse_?_mv/mm` 带缩放参数，KML NIST 接口无。`y = alpha*op(A)*x + beta*y` 需拆解为 dscal + daxpy 两步（见案例）；`beta == 0` 时可省 dscal，`alpha == 1 && beta == 0` 时直接替换零补偿。
2. **转置表达**：`SPARSE_OPERATION_TRANSPOSE/NON_TRANSPOSE` → 传址字符 `'T'/'N'`。
3. **描述符 descr**：MKL `matrix_descr` 的 `SPARSE_MATRIX_TYPE_SYMMETRIC` 等属性 KML 直接接口不识别——只存一半的对称矩阵需展开完整存储，或改用 `kml_sparse_?csrsymv`（对称专用）。
4. **索引基数**：MKL create 时 `SPARSE_INDEX_BASE_ONE/ZERO` 可选；KML NIST 接口约定 1-based（ia/ja 数组语义需核对，必要时整体平移）。
5. **CSR 四数组 → 三元组**：create_csr 的 (rows_start, rows_end) 两数组对应 NIST 的单一行指针 pntrb（长度 m，配合 1-based 语义 rows_end[i] == pntrb[i+1]），数据结构通常无需改动。
6. **性能提示**：MKL 的 hint/optimize 是重复调用场景的优化手段；KML 无此阶段，删除即可，性能由库内部决定。
