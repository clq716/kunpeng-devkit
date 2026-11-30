# 规则类型：结构性重写 —— FFT（Dfti 描述符 → kml_fft_plan）

---

## MKL-FFT → KML_FFT（接口模型不同，需重写）

**可替换性**：KML_FFT 与 MKL DFTI 接口不一致，需根据代码逻辑替换。

MKL 用「CreateDescriptor → SetValue → CommitDescriptor」三步构建；KML 仿 FFTW 风格，根据问题类型（1d/2d/3d、c2c/r2c/c2r/r2r、split/guru/many）直接选用对应 `kml_fft_plan_*` 接口，参数通过结构体传入。

接口映射：

| MKL 接口 | KML 对应接口 | 说明 |
|----------|-------------|------|
| DftiCreateDescriptor + DftiSetValue + DftiCommitDescriptor | kml_fft_plan_dft[_1d/2d/3d]、kml_fft_plan_dft_c2r[...]、kml_fft_plan_dft_r2c[...]、kml_fft_plan_guru64_dft[...]、kml_fft_plan_many_dft[...]、kml_fft_plan_r2r[...] | 按 C2C/R2C/C2R/R2R 问题类型选 plan |
| DftiComputeForward | kml_fft_execute、kml_fft_execute_dft、kml_fft_execute_split_dft、kml_fft_execute_dft_r2c、kml_fft_execute_split_dft_r2c | C2C/R2C 用 Forward 对应的 c2c/r2c 执行函数 |
| DftiComputeBackward | kml_fft_execute_dft_c2r、kml_fft_execute_split_dft_c2r 等 | C2R 用 Backward 对应的 c2r 执行函数 |
| DftiFreeDescriptor | kml_fft_destroy_plan、kml_fft_free | 释放资源 |
| DftiCopyDescriptor / DftiGetValue / DftiErrorClass / DftiErrorMessage | 无对应 | 需删除或自行实现 |

三步定位法（从 DFTI 参数组合推导 KML plan 接口名，按官方清单槽位顺序组成；勿机械套公式，以下方组合示例与映射表为准）：

```text
kml_fft_plan_ + 形态前缀（空 | many | guru | guru64）
             + split（仅 guru/guru64 且分离存储）
             + dft（c2c/c2r/r2c 有该段；r2r 系无，如 many_r2r/r2r_1d）
             + 方向段（空 = C2C | c2r | r2c）
             + 维度段（仅基础形态：_1d/_2d/_3d；many/guru 系无维度段）
```

**第一步：定方向**（读 `DftiCreateDescriptor` 的 domain 参数 + `DftiCompute*` 调用）：

| MKL 参数组合 | 变换类型 | 接口名关键词 |
|---|---|---|
| DFTI_COMPLEX + DftiComputeForward/Backward | C2C | `dft`（无方向后缀） |
| DFTI_REAL + DftiComputeForward | R2C | `r2c` |
| DFTI_REAL + DftiComputeBackward | C2R | `c2r` |

**第二步：定存储**（读 `DFTI_COMPLEX_STORAGE`）：

| DFTI 值 | 数据布局 | 接口名关键词 |
|---|---|---|
| DFTI_COMPLEX_COMPLEX（默认） | 交织（complex 类型数组） | 无 `split` |
| DFTI_REAL_REAL | 分离（ri/ii 两个 double 数组） | `split` |

**第三步：定形态**（读 rank / DFTI_NUMBER_OF_TRANSFORMS / DFTI_*_STRIDES）：

| 条件 | 接口名形态前缀 |
|---|---|
| rank=1/2/3，连续存储（无 STRIDES 设置），单变换（NUMBER_OF_TRANSFORMS=1） | `dft` + `_1d`/`_2d`/`_3d` |
| NUMBER_OF_TRANSFORMS>1，等距批量，无 STRIDES | `many_` |
| 任意 STRIDES/DISTANCE、嵌套批量、rank>3 | `guru_`（32 位长度）/ `guru64_`（超 2^31 元素或需 iodim64） |

**组合示例**：

```text
DFTI_COMPLEX + DFTI_REAL_REAL + 有 STRIDES + 有批量
  → kml_fft_plan_guru64_split_dft          （方向=dft, 存储=split, 形态=guru64）

DFTI_REAL + Forward + rank=1 + 连续 + NUMBER_OF_TRANSFORMS=4
  → kml_fft_plan_many_dft_r2c              （方向=r2c, 存储=交织, 形态=many）

DFTI_REAL + Backward + rank=3 + 交织 + 单变换
  → kml_fft_plan_dft_c2r_3d                （方向=c2r, 存储=交织, 形态=3d）
```

execute 函数跟随 plan 类型（选法见上表 `DftiComputeForward`/`DftiComputeBackward` 两行）。

DFTI 参数 → KML 参数落点：

| DFTI 参数 | KML 承载位置 |
|---|---|
| length[]（维度长度） | dims[i].n |
| DFTI_INPUT_STRIDES / DFTI_OUTPUT_STRIDES | dims[i].is / dims[i].os |
| DFTI_NUMBER_OF_TRANSFORMS | howmany_dims[0].n |
| DFTI_INPUT_DISTANCE / DFTI_OUTPUT_DISTANCE | howmany_dims[0].is / howmany_dims[0].os |
| DFTI_PLACEMENT（INPLACE / NOT_INPLACE） | plan 的 in/out 传相同指针（inplace）/ 不同指针（非 inplace） |
| DFTI_THREAD_LIMIT | kml_fft_plan_with_nthreads / kml_fft_init_threads |
| DFTI_FORWARD_SCALE / DFTI_BACKWARD_SCALE | 无对应 scale 参数（execute 后自行乘缩放系数；仅半精度 kml_ffth 提供 *_scale 执行接口） |
| DFTI_CONJUGATE_EVEN_STORAGE | R2C/C2R 输出格式（交织用 complex，分离用 split） |

迁移示例（C2C 变换）：

```cpp
// 迁移前（MKL DFTI）
#include "mkl_dfti.h"
DFTI_DESCRIPTOR_HANDLE desc_handle = NULL;
MKL_LONG rank = 2, length[2] = {2, 3};
MKL_LONG istrides[3] = {0, 3, 1}, ostrides[3] = {0, 3, 1};
MKL_LONG howmany = 2, idistance = 6, odistance = 6;
MKL_LONG s = DftiCreateDescriptor(&desc_handle, DFTI_DOUBLE, DFTI_COMPLEX, rank, length);
s = DftiSetValue(desc_handle, DFTI_PLACEMENT, DFTI_NOT_INPLACE);
s = DftiSetValue(desc_handle, DFTI_INPUT_STRIDES, istrides);
s = DftiSetValue(desc_handle, DFTI_OUTPUT_STRIDES, ostrides);
s = DftiSetValue(desc_handle, DFTI_COMPLEX_STORAGE, DFTI_REAL_REAL);
s = DftiSetValue(desc_handle, DFTI_NUMBER_OF_TRANSFORMS, howmany);
s = DftiSetValue(desc_handle, DFTI_INPUT_DISTANCE, idistance);
s = DftiSetValue(desc_handle, DFTI_OUTPUT_DISTANCE, odistance);
s = DftiCommitDescriptor(desc_handle);
DftiComputeForward(desc_handle, ri, ii, ro, io);
DftiFreeDescriptor(&desc_handle);
```

```cpp
// 迁移后（KML_FFT，guru split 接口等价实现）
#include "kfft.h"
int rank = 2;
kml_fft_iodim64 *dims = (kml_fft_iodim64*)kml_fft_malloc(sizeof(kml_fft_iodim64) * rank);
dims[0].n = 2; dims[0].is = 3; dims[0].os = 3;
dims[1].n = 3; dims[1].is = 1; dims[1].os = 1;
int howmany_rank = 1;
kml_fft_iodim64 *howmany_dims = (kml_fft_iodim64*)kml_fft_malloc(sizeof(kml_fft_iodim64) * howmany_rank);
howmany_dims[0].n = 2; howmany_dims[0].is = 6; howmany_dims[0].os = 6;
double *ri = (double*)kml_fft_malloc(sizeof(double) * 12);
double *ii = (double*)kml_fft_malloc(sizeof(double) * 12);
double *ro = (double*)kml_fft_malloc(sizeof(double) * 12);
double *io = (double*)kml_fft_malloc(sizeof(double) * 12);
// ... 填充输入数据 ...
kml_fft_plan plan = kml_fft_plan_guru64_split_dft(rank, dims, howmany_rank, howmany_dims, ri, ii, ro, io, KML_FFT_ESTIMATE);
kml_fft_execute_split_dft(plan, ri, ii, ro, io);
kml_fft_destroy_plan(plan);
kml_fft_free(howmany_dims); kml_fft_free(dims);
kml_fft_free(ri); kml_fft_free(ii); kml_fft_free(ro); kml_fft_free(io);
```

---

# 可复制案例

接口名按上方三步定位法推导，套用以下两类典型案例；带 STRIDES + 批量的 guru split 场景见上方「迁移示例（C2C 变换）」。

## 案例一：C2C 一维基础（无 STRIDES、单变换、交织）

```cpp
// 迁移前（MKL DFTI）
#include "mkl_dfti.h"
DFTI_DESCRIPTOR_HANDLE handle;
MKL_LONG n = 1024;
DftiCreateDescriptor(&handle, DFTI_DOUBLE, DFTI_COMPLEX, 1, &n);
DftiSetValue(handle, DFTI_PLACEMENT, DFTI_NOT_INPLACE);
DftiCommitDescriptor(handle);
DftiComputeForward(handle, in, out);
DftiFreeDescriptor(&handle);
```

```cpp
// 迁移后（KML_FFT：方向=C2C，存储=交织，形态=1d → kml_fft_plan_dft_1d）
#include "kfft.h"
int n = 1024;
kml_fft_plan plan = kml_fft_plan_dft_1d(n, in, out, KML_FFT_FORWARD, KML_FFT_ESTIMATE);
kml_fft_execute(plan);          // 非 inplace 由 in/out 不同指针表达
kml_fft_destroy_plan(plan);
```

链接：`gcc ... -lkfft`（单精度变体见文末说明）。

## 案例二：R2C 等距批量（连续存储、批量、交织）

```cpp
// 迁移前（MKL DFTI：REAL + Forward + rank=1 + NUMBER_OF_TRANSFORMS=4）
#include "mkl_dfti.h"
DFTI_DESCRIPTOR_HANDLE handle;
MKL_LONG n = 8, howmany = 4;
DftiCreateDescriptor(&handle, DFTI_DOUBLE, DFTI_REAL, 1, &n);
DftiSetValue(handle, DFTI_NUMBER_OF_TRANSFORMS, howmany);
DftiSetValue(handle, DFTI_PLACEMENT, DFTI_NOT_INPLACE);
DftiCommitDescriptor(handle);
DftiComputeForward(handle, rin, rout);   // rout 为 complex 数组，长度 4*(8/2+1)
DftiFreeDescriptor(&handle);
```

```cpp
// 迁移后（KML_FFT：方向=r2c，存储=交织，形态=many → kml_fft_plan_many_dft_r2c）
#include "kfft.h"
int n = 8, howmany = 4;
int rank = 1, nn[1] = {n};
// 签名：kml_fft_plan_many_dft_r2c(rank, n, howmany, in, inembed, istride, idist,
//                                 out, onembed, ostride, odist, flags)
// 输出为 complex 数组（交织），单变换输出长度 n/2+1
kml_fft_plan plan = kml_fft_plan_many_dft_r2c(rank, nn, howmany, rin, NULL, 1, n,
                                              rout, NULL, 1, n/2+1, KML_FFT_ESTIMATE);
kml_fft_execute_dft_r2c(plan, rin, rout);
kml_fft_destroy_plan(plan);
```

## 案例三：C2R 一维基础（REAL + Backward，交织、单变换）

```cpp
// 迁移前（MKL DFTI：DFTI_REAL + DftiComputeBackward → C2R）
#include "mkl_dfti.h"
DFTI_DESCRIPTOR_HANDLE handle;
MKL_LONG n = 1024;
DftiCreateDescriptor(&handle, DFTI_DOUBLE, DFTI_REAL, 1, &n);
DftiSetValue(handle, DFTI_PLACEMENT, DFTI_NOT_INPLACE);
DftiCommitDescriptor(handle);
DftiComputeBackward(handle, cin, rout);   // cin 为 complex 数组（长度 n/2+1），rout 为 real 数组（长度 n）
DftiFreeDescriptor(&handle);
```

```cpp
// 迁移后（KML_FFT：方向=C2R，存储=交织，形态=1d → kml_fft_plan_dft_c2r_1d）
#include "kfft.h"
int n = 1024;
// C2R 输入为 n/2+1 个 kml_fft_complex（共轭对称半谱），输出为 n 个 double，与 MKL 语义一致
kml_fft_plan plan = kml_fft_plan_dft_c2r_1d(n, cin, rout, KML_FFT_ESTIMATE);
kml_fft_execute_dft_c2r(plan, cin, rout);  // 签名：(const kml_fft_plan p, kml_fft_complex *in, double *out)
kml_fft_destroy_plan(plan);
```

链接：`gcc ... -lkfft`。单精度变体：接口整体前缀 `kml_fft_` → `kml_fftf_`（类型 `kml_fftf_complex`/`kml_fftf_plan`，如 `kml_fftf_plan_dft_c2r_1d`/`kml_fftf_execute_dft_c2r`，输出为 float），链接 `-lkfftf`。
