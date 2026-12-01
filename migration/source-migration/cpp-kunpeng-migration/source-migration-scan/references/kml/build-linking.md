# 规则类型：构建系统与链接修改

---

## 输入 / 输出契约

| 方向 | 项 | 说明 |
|------|----|------|
| 输入 | DevKit 报告 | 链接组合缺失（链接选项无 quickfix）、`-lmkl_rt`/`-lmkl_*`/`-lfftw*` 残留 |
| 输入 | KML 安装渠道 | install-kml 自动安装（产出 kml_path.txt）或 HPCKit modulefile（setvars.sh 所属环境模块），决定 include/lib 路径布局（B.2） |
| 输出 | 构建系统文件修改 | 按 B.1 总表选链接组合，经 B.3–B.5 模板落地；x86 配置段保留原 MKL 链接 |
| 验证 | 双架构编译通过 | x86 配置段保留原 MKL 链接编译通过（确认改动未破坏原有构建），aarch64 配置段用 B.1 的 KML 链接组合编译通过（确认新平台链接正确） |

# 可复制案例

## B.1 链接选项替换总表（按子库）

MKL 侧通常统一 `-lmkl_rt`（运行时调度），KML 侧须按实际使用的子库选择链接组合（或改写完成后改用 KML_RT 单一运行时库，见下方 B.1.1）：

| 使用场景 | MKL 链接 | KML 链接 |
|---------|---------|---------|
| 仅 BLAS（`cblas_*`） | `-lmkl_rt` | `-lkblas` |
| BLAS + LAPACK | `-lmkl_rt` | `-lklapack_full -lkblas -lkservice` |
| VML / MATH（`v?*`、imf） | `-lmkl_rt` | VML：`-lkvml -lkm`；MATH：`-lkm` |
| SPBLAS（稀疏） | `-lmkl_rt` | `-lkspblas`（SPBLAS 场景另加 `-lkblas`，见 [spblas.md](spblas.md)） |
| FFT | `-lmkl_rt` | `-lkfft`（单精度 `-lkfftf`） |
| ISS 迭代求解器 | `-lmkl_rt` | `-lksolver -lklapack_full -lkservice -lkblas -lstdc++` |
| SCADSS 直接法（PARDISO 场景） | `-lmkl_rt` | `-lkscasolver -lklapack_full -lkservice -lkblas -lstdc++`（**需 mpicc**） |
| SCALAPACK（集群 MPI 场景） | BLACS/ScaLAPACK 专属链接组 | `-lkscalapack -lklapack -lkservice -lkblas`（需 mpicc） |

> 注意：`-lkml_blas`/`-lkml_lapack` 不是有效链接名（`libkml_blas.so` 不存在），链接名以 `-lkblas`/`-lklapack_full` 为准。服务库头文件与库文件命名不对称：头文件为 `kml_service.h`（官方部分文档误写为 `kservice.h`，以目标机 `$KML_INCLUDE` 实际为准），但链接名仍是 `-lkservice`（`libkml_service.so` 不存在），不得从头文件名推断链接名。

## B.1.1 备选：KML_RT 运行时动态库（单一链接）

KML 提供 KML_RT 运行时动态库（`-lkml_rt`），机制上对应 MKL 的 `mkl_rt` 单一动态库，可免于按子库选组合：

```bash
gcc main.c -o main -I /usr/local/kml/include -L /usr/local/kml/lib -lkml_rt
```

适用条件与注意事项：

1. 不是 MKL 兼容层：KML_RT 提供的是 KML 函数符号，源码须先完成函数名/参数改写（头文件仍用各库头文件如 `kblas.h`）。仅把 `-lmkl_rt` 换成 `-lkml_rt` 而不改代码会链接失败。
2. 覆盖范围：BLAS、SPBLAS、FFT（含 omp/mpi 变体）、CONV、VSL、EIGENSOLVER、SOLVER（单机/集群）、LAPACK、SCALAPACK、IPL；不含 VML/SVML/MATH（仍需单独链 `-lkvml`/`-lksvml`/`-lkm`）。
3. 版本选择靠环境变量（运行时，默认值）：`KML_BLAS_TYPE` 默认 pthread（可选 nolocking/locking/omp）、`KML_SPBLAS_TYPE` 默认 single（可选 multi）、`KML_FFT_TYPE` 默认常规（可选 omp/mpi）、`KML_IPL_TYPE` 默认非 omp。例如 `export KML_BLAS_TYPE=omp`。
4. LAPACK/SCALAPACK/EIGENSOLVER/IPL 依赖：经 KML_RT 使用这四类函数时，KML 安装目录须包含 `libklapack_full.so`（IPL）与 `libkscalapack_full.so`（HPCKit 安装默认包含），且需 `export KML_BLAS_TYPE=omp`。

## B.2 微架构与线程变体目录选择

KML 库文件按发行渠道分两种目录布局，`-L` 须指向具体变体子目录（以安装产物 `find` 结果为准，install-kml 输出的 `KML_LIB` 已含正确子目录）：

BoostKit 布局（默认 `/usr/local/kml`，按线程模型分目录）：

```text
/usr/local/kml/lib/
├── kblas/{locking,nolocking,omp,pthread}/    # BLAS：线程安全策略/线程后缀
├── kvml/{multi,single}/                       # VML：多线程/单线程
└── kspblas/{multi,single}/                    # SPBLAS：多线程/单线程
```

HPCKit 布局（`$KMLROOT`，按目标微架构分目录）：

```text
$KMLROOT/lib/{neon,sve512,sme}/kblas/multi
```

选择规则：

```bash
# BoostKit：OpenMP 并行应用选 omp，串行选 nolocking，按现有线程模型对应
gcc app.c -o app -L/usr/local/kml/lib/kblas/omp -lkblas

# HPCKit：按目标机器 CPU 微架构选 neon（默认兼容）/sve512/sme
gcc app.c -o app -L$KMLROOT/lib/neon/kblas/multi -lkblas

# 运行期动态库定位（否则运行时找不到 .so）
export LD_LIBRARY_PATH=/usr/local/kml/lib/kblas/omp:$LD_LIBRARY_PATH   # HPCKit 安装则为 $KMLROOT/lib/neon
```

### B.2.1 线程数设置（`mkl_set_num_threads` 迁移，按库拆分）

MKL 的 `mkl_set_num_threads(n)` 是全局线程设置，KML 无全局接口，按实际使用的子库拆分：

```cpp
// 迁移前（MKL）：全局设置线程数
#include "mkl.h"
mkl_set_num_threads(4);

// 迁移后（KML）：按库拆分
#include "kblas.h"
#include "kspblas.h"
BlasSetNumThreads(4);                    // KML_BLAS（kblas.h），numThreads 要求 >0
kml_set_thread_num(4);                   // KML_SPBLAS（kspblas.h），入参 thread_num 取值 1~256（不可重入），返回 kml_sparse_status_t
```

> 其余子库无 `mkl_set_num_threads` 全局对应：FFT 用 `kml_fft_init_threads()` + `kml_fft_plan_with_nthreads(n)`（迁移指南映射，详见 [structural-rewrite/fft.md](./structural-rewrite/fft.md)）；VML 无线程设置函数，单/多线程能力由链接库版本路径 `.../kvml/single|multi` 决定（见上方 B.2 目录布局）；LAPACK 开发指南无线程函数章节，并行能力随所链接的多线程 KML_BLAS（`.../kblas/multi`）提供。KML_BLAS 亦支持环境变量 `BLAS_NUM_THREADS=4` / `OMP_NUM_THREADS=4`（两者同设时 `BLAS_NUM_THREADS` 优先）。

## B.3 Bazel 模板（`.bazelrc`）

```python
# 迁移前（链接 Intel MKL）
build --linkopt=-lmkl_rt

# 迁移后（aarch64 段链接 KML，x86 段保留 MKL）
build:linux_aarch64 --linkopt=-L/usr/local/kml/lib/kblas/omp
build:linux_aarch64 --linkopt=-lkblas
build:linux_aarch64 --linkopt=-lklapack_full
build:linux_aarch64 --linkopt=-lkservice
# x86 配置段不动：build:linux_x86_64 --linkopt=-lmkl_rt
```

## B.4 CMake 模板（含 FindKML 兜底）

```cmake
if(CMAKE_SYSTEM_PROCESSOR STREQUAL "aarch64")
    # 变量来源优先级：install-kml 产出的 kml_path.txt（导出 KML_ROOT，BoostKit 主链路）
    # → HPCKit setvars.sh（KMLROOT）→ BoostKit 默认安装路径兜底
    set(KML_ROOT "$ENV{KML_ROOT}")
    if(NOT KML_ROOT)
        set(KML_ROOT "$ENV{KMLROOT}")
    endif()
    if(NOT KML_ROOT)
        set(KML_ROOT /usr/local/kml)
    endif()
    include_directories(${KML_ROOT}/include)
    # BoostKit 布局为 lib/kblas/{omp,multi,...}；HPCKit 布局才是 lib/neon|sve512|sme/kblas/multi（见 B.2）
    link_directories(${KML_ROOT}/lib/kblas/omp)
    target_link_libraries(${TARGET_NAME} kblas klapack_full kservice)
else()
    target_link_libraries(${TARGET_NAME} mkl_rt)  # x86 保留 MKL
endif()
```

`find_package` 失败时的自定义 FindKML 模块片段：

```cmake
SET(KML_BLAS_INCLUDE_SEARCH_PATHS $ENV{KML_ROOT}/include /usr/local/kml/include)
SET(KML_BLAS_LIB_SEARCH_PATHS $ENV{KML_ROOT}/lib/kblas/omp/ /usr/local/kml/lib/kblas/omp/)
# HPCKit 安装改用 lib/neon|sve512|sme 布局，见 B.2
FIND_PATH(KML_INCLUDE_DIR NAMES kblas.h PATHS ${KML_BLAS_INCLUDE_SEARCH_PATHS})
FIND_LIBRARY(KML_LIB NAMES kblas PATHS ${KML_BLAS_LIB_SEARCH_PATHS})
```

## B.5 Make 模板

```makefile
ifeq ($(shell uname -m),aarch64)
    KMLROOT ?= /usr/local/kml
    CFLAGS   += -I$(KMLROOT)/include
    LDFLAGS  := $(patsubst -lmkl%,,$(LDFLAGS))   # 移除所有 -lmkl* 选项
    LDFLAGS  += -L$(KMLROOT)/lib/kblas/omp -lkblas -lklapack_full -lkservice
endif
```
