# 报告不覆盖场景特例（变形替换改写手册 + 非 MKL 库直换速查）

> 报告直换条目按报告执行；报告置空条目（replacement 为空）与报告无条目的场景，按本文改写——`mkl_*` 专有扩展/LAPACKE/SVML/FFTW f77 的变形替换，以及非 MKL 库（FFTW/OpenBLAS）直换速查。

---

## MKL 专有扩展速查（mkl_* 无同名 KML 对应接口）

> KML 接口使用门槛：
> 1. KML 官方开发指南收录的接口：直接使用；
> 2. 头文件有原型但指南未收录（如 `$KML_INCLUDE/kml_service.h` 的 `KmlAllocate`/`KmlCalloc`/`KmlFree`）：须同时满足 ① 目标机头文件原型存在 ② 依赖库可链接（如 `-lkservice`）③ 双架构编译通过，并在代码注释或迁移记录标注"未文档化接口，KML 升级时复核"。推荐路径为 `aligned_alloc`/`free`（见下方「MKL 内存管理族」节），此类接口仅在验证通过时作为零改动替代，且不得与标准库交叉配对；
> 3. 头文件与 C 标准库均无原型的符号：禁止引入，回退按下表重做。

| MKL 专有扩展 | 替代方案 |
|---|---|
| `mkl_malloc`/`mkl_calloc`/`mkl_realloc`/`mkl_free` | C 标准库变形替换，代码级改写手册见下方「MKL 内存管理族」节 |
| `mkl_set_num_threads` | KML 无全局接口，按库拆分：BLAS 用 `BlasSetNumThreads`（kblas.h）、SPBLAS 用 `kml_set_thread_num`（kspblas.h）、FFT 用 `kml_fft_init_threads()` + `kml_fft_plan_with_nthreads(n)`；线程能力差异与 `BLAS_NUM_THREADS` 环境变量见 [build-linking.md](./build-linking.md) B.2.1 |
| `mkl_get_version_string` | KML 无单一全局接口，按库拆分：`KBLASGetVersion`/`KSPBLASGetVersion`/`KVMLGetVersion`/`KFFTGetVersion` 等结构体返回（kblas.h/kspblas.h 等），字符串需自行拼接 |
| `mkl_free_buffers`/`mkl_mem_stat` | 无对应（MKL 内存统计服务），按最小修改原则（只加宏隔离、不改写原逻辑）宏隔离保留 |

---

## MKL 内存管理族变形替换（mkl_malloc/mkl_calloc/mkl_realloc/mkl_free）

改写代码如下（速查与门槛裁决见上方「MKL 专有扩展速查」节）：

```cpp
// 迁移前（MKL）
double *p = (double *)mkl_malloc(bytes, 64);
double *q = (double *)mkl_calloc(n, sizeof(double), 64);
double *r = (double *)mkl_realloc(p, new_bytes);
mkl_free(p);

// 迁移后（C 标准库）
#include <stdlib.h>
#include <string.h>
size_t p_al = ((bytes + 63) / 64) * 64;               // aligned_alloc 要求 size 为 alignment 整数倍，须向上取整
double *p = (double *)aligned_alloc(64, p_al);         // mkl_malloc(size, align) → aligned_alloc(align, size)，参数顺序相反
double *q = (double *)aligned_alloc(64, ((n * sizeof(double) + 63) / 64) * 64);
memset(q, 0, n * sizeof(double));                     // mkl_calloc = aligned_alloc + memset 清零
double *r = (double *)aligned_alloc(64, ((new_bytes + 63) / 64) * 64);
memcpy(r, p, bytes < new_bytes ? bytes : new_bytes);  // mkl_realloc = 新块 + memcpy + free 旧块
free(p);   // mkl_free → free，配对关系不变
free(r);
```

约束：

- 分配/释放两端必须一起改，只改一端会报 `undefined reference to mkl_malloc|mkl_free` 链接错误；`mkl_free` 只替换释放原 MKL 分配内存的调用，不得误替换标准 `malloc` 配对的 `free`
- 标准库路径内 `aligned_alloc` 配 `free`；若改用 KML 未文档化接口 `KmlAllocate`/`KmlCalloc`/`KmlFree`（kml_service.h，签名与 MKL 一致、需链接 `-lkservice`），须满足上方 KML 接口使用门槛第 2 档，不得与标准库交叉配对
- `kml_fft_malloc`/`kml_fft_free` 仅限 KML_FFT 内部配对使用，不能替换 `mkl_malloc`/`mkl_free`
- `aligned_alloc` 需 C11（`-std=c11`/`-std=gnu11`）或 C++17；旧标准项目可用 `posix_memalign(&ptr, alignment, size)`（返回 int 状态码，参数顺序不同）

---

## LAPACKE（KML 无 C 封装，两个替代方案）

**方案一（推荐）：改用 Fortran 接口**——C 调用时函数名加下划线、参数全为指针、无 `LAPACK_COL_MAJOR` 布局参数（KML 按列主序）：

```cpp
// 迁移前（LAPACKE C 接口）
#include "mkl.h"
int info = LAPACKE_dgetrf(LAPACK_COL_MAJOR, m, n, a, lda, ipiv);

// 迁移后（KML Fortran 接口）
#include "klapack.h"
int info;
dgetrf_(&m, &n, a, &lda, ipiv, &info);
```

链接：`gcc ... -lklapack_full -lkblas -lkservice`。

**方案二：自编 Netlib LAPACKE**——若工程大量使用 LAPACKE 且不便逐个改写，编译开源 Netlib LAPACK 时加 `-DLAPACKE=ON` 生成 `liblapacke.a`，底座仍用 KML：

```bash
gcc app.c -o app -fopenmp \
  -I /path/lapack-3.9.1/LAPACKE/include -I $KML_LAPACK_ROOT/include \
  -L $KML_LAPACK_ROOT/lib64 -l:liblapacke.a -l:libklapack.a \
  -L $ADAPT_ROOT -l:liblapack_adapt.a \
  -L $KML_BLAS_ROOT -lkblas -l:libkservice.a -lgfortran -lm
```

---

## SVML 非等宽 / 无对应函数

符号命名规则：`_ZGVnN2v_` 前缀 = double（128 位 NEON 2 lane）；`_ZGVnN4v_` = float（128 位 NEON 4 lane）；尾缀 `v` = 单向量入参，`vv` = 双向量入参（pow/atan2）。

非等宽条目（非等宽指 KML 未提供与 MKL 相同向量 lane 宽度的实现；如 `__svml_sin4` 为 double 4-wide，KML 仅有 2-wide `_ZGVnN2v_sin`）：按 KML 支持的宽度分块循环调用，或改回标量函数。

KML 无对应函数（acos/asin/erf/log2/exp10/cbrt/hypot 等）：改回标准标量 `acos`/`erf` 等，交给编译器自动向量化（GCC/毕昇向量化调用 KML_SVML 的方法见《Kunpeng HPCKit 开发指南》"KML_SVML库函数说明 > 编译器自动向量化"章节）。

手工调用 `__svml_*` 的场景（罕见，见于手工向量化代码）：改回标量函数交编译器向量化；确需保留的按等宽符号对照替换并链接 KML_SVML。

---

## MKL VML（vsSin/vdExp → vssin/vdexp，仅函数名差异）

官方迁移指南确认 KML_VML 与 MKL VML 所有接口入参完全一致，仅函数名存在差异（`v?Sin`→`v?sin`、`v?Exp`→`v?exp`），改名后源码其余部分不动：

```cpp
// 迁移前（MKL VML）
#include "mkl_vml.h"
int n = 1024;
vsSin(n, a, y);        // y[i] = sin(a[i])，单精度
vdExp(n, a, y);        // y[i] = exp(a[i])，双精度

// 迁移后（KML_VML）
#include "kvml.h"
int n = 1024;
vssin(n, a, y);
vdexp(n, a, y);
```

链接：`gcc ... -lkvml -lkm`（VML 无线程设置函数，单/多线程能力由库版本路径 `.../kvml/single|multi` 决定）。

---

## FFTW Fortran 接口差异 / 适配层

FFTW f77 接口与 KML_FFT Fortran 接口定义不同但逻辑相同，需在 KML_FFT 外封装适配 f77 的头文件；f90/f03 参考 KML_FFT 开发指南。

不改源码的适配层方案：下载鲲鹏数学库开源适配层（https://gitee.com/openeuler/kml_adapter），在 `kml_fft_adapter` 目录执行 `sh build.sh` 生成 `libfftw3.so`/`libfftw3f.so`，替换原 fftw 链接并加入 `LD_LIBRARY_PATH`。

---

## 非 MKL 库直换速查

FFTW → KML_FFT 前缀全局替换（`fftw_` → `kml_fft_`，单精度 `fftwf_` → `kml_fftf_`，宏 `FFTW_*` → `KML_FFT_*`，头文件替换见下方代码；链接 `-lfftw3` → `-lkfft`、`-lfftw3f` → `-lkfftf`）：

```cpp
// 迁移前                          // 迁移后
#include <fftw3.h>                 #include <kfft.h>
fftw_plan p = fftw_plan_dft_1d(   kml_fft_plan p = kml_fft_plan_dft_1d(
    N, in, out,                        N, in, out,
    FFTW_FORWARD, FFTW_ESTIMATE);      KML_FFT_FORWARD, KML_FFT_ESTIMATE);
fftw_execute(p);                   kml_fft_execute(p);
fftw_destroy_plan(p);              kml_fft_destroy_plan(p);
```

OpenBLAS → KML_BLAS：标准 CBLAS 接口两边同名，`#include <cblas.h>` → `#include "kblas.h"`，链接 `-lopenblas` → `-lkblas`，源码零改动。

icc LIBM 专有改名：`__powr8i4` → `powr8i4`（80 位扩展精度幂，唯一改名项；其余 sin/cos/exp 等同名直用，链接 `-lkm`）。
