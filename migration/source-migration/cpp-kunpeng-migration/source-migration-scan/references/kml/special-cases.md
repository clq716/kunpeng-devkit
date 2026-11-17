# 报告不覆盖场景特例（置空条目出路 + 非 MKL 库直换速查）

> 报告直换条目（replacement 非空）按报告直接执行，无需本文。本文覆盖两类报告不处理的内容：① **白名单置空条目的改写出路**——LAPACKE C 接口（KML 无封装）、SVML 非等宽/无对应、FFTW Fortran 接口差异；② **非 MKL 白名单库直换速查**——FFTW/OpenBLAS/LIBM 等不在 MKL 白名单内的符号，报告不覆盖，本文是唯一出处。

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

**符号命名规则**：`_ZGVnN2v_` 前缀 = double（128 位 NEON 2 lane）；`_ZGVnN4v_` = float（128 位 NEON 4 lane）；尾缀 `v` = 单向量入参，`vv` = 双向量入参（pow/atan2）。

**非等宽条目**（如 `__svml_sin4`——double 4-wide，KML 仅有 2-wide `_ZGVnN2v_sin`）：按 KML 支持的宽度分块循环调用，或改回标量函数。

**KML 无对应函数**（acos/asin/erf/log2/exp10/cbrt/hypot 等）：改回标准标量 `acos`/`erf` 等，交给编译器自动向量化——GCC 向量化调用 KML_SVML 见《Kunpeng HPCKit 开发指南》"KML_SVML库函数说明 > 编译器自动向量化 > GCC向量化方法"；毕昇编译器见同章节"毕昇编译器向量化方法"。

**手工调用 `__svml_*` 的特殊场景**（罕见，见于手工向量化代码）：推荐删除手工调用改回标量函数交编译器向量化；坚持保留的按等宽符号对照替换并链接 KML_SVML。

---

## FFTW Fortran 接口差异 / 适配层

**Fortran f77 接口**：FFTW f77 接口与 KML_FFT Fortran 接口定义不同但逻辑相同，需在 KML_FFT 外封装适配 f77 的头文件；f90/f03 参考 KML_FFT 开发指南。

**适配层零改动方案**（源码不便改动时）：下载鲲鹏数学库开源适配层（https://gitee.com/openeuler/kml_adapter），在 `kml_fft_adapter` 目录执行 `sh build.sh` 生成 `libfftw3.so`/`libfftw3f.so`，直接替换软件原链接的 fftw 库并加入 `LD_LIBRARY_PATH`。

---

## 非 MKL 白名单库直换速查（advisor 报告与 MKL 白名单均不覆盖）

**FFTW → KML_FFT 前缀全局替换**（MKL 白名单只收 MKL 符号，fftw_* 不在内，报告不给 quickfix）：

```text
fftw_ 前缀接口  → kml_fft_ 前缀
fftwf_ 前缀接口 → kml_fftf_ 前缀
FFTW_ 宏常量   → KML_FFT_ 宏常量
#include <fftw.h> → #include <kfft.h>
链接 -lfftw3 → -lkfft，-lfftw3f → -lkfftf
```

```cpp
// 迁移前                          // 迁移后
#include <fftw3.h>                 #include <kfft.h>
fftw_plan p = fftw_plan_dft_1d(   kml_fft_plan p = kml_fft_plan_dft_1d(
    N, in, out,                        N, in, out,
    FFTW_FORWARD, FFTW_ESTIMATE);      KML_FFT_FORWARD, KML_FFT_ESTIMATE);
fftw_execute(p);                   kml_fft_execute(p);
fftw_destroy_plan(p);              kml_fft_destroy_plan(p);
```

**OpenBLAS → KML_BLAS**：标准 CBLAS 接口两边同名，`#include <cblas.h>` → `#include "kblas.h"`，链接 `-lopenblas` → `-lkblas`，源码零改动。

**icc LIBM 专有改名**：`__powr8i4` → `powr8i4`（80 位扩展精度幂，唯一改名项；其余 sin/cos/exp 等同名直用，链接 `-lkm`）。
