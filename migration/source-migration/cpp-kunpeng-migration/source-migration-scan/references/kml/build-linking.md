# 规则类型：构建系统与链接修改

---

## 构建系统链接修改（通用）

### KML 各子库链接名速查

各子库（KML_BLAS、KML_LAPACK、KML_VML、KML_MATH、KML_SPBLAS、KML_FFT、KML_SOLVER 单机迭代/集群直接法）的链接选项见下方 B.1 替换总表（含 MKL 侧对照）；CMake / Bazel / Make 模板见 B.3–B.5。

### 环境变量

```bash
# HPCKit 安装后加载（以 gcc 工具链为例；运行期 LD_LIBRARY_PATH 定位见 B.2）
source /path-to-HPCKit/HPCKit/latest/modulefiles/kml/gcc/env/setvars.sh
```

### KML 安装（BoostKit RPM 渠道）

HPCKit 之外，KML 也可经 BoostKit RPM 由迁移流程自动安装（下载主链路 OBS zip、兜底 oepkgs RPM）：

```bash
"${AI_MIGRATION_DIR}/ai-migration" source-migration install-kml --work-dir "$WORK_DIR"
```

成功后写入 `$WORK_DIR/reports/kml_path.txt` 三键：`KML_ROOT`（安装根目录，如 `/usr/local/kml`）、`KML_INCLUDE`（`kblas.h` 所在目录）、`KML_LIB`（`libkblas.so` 所在目录）。构建系统读取方式：

```bash
source "$WORK_DIR/reports/kml_path.txt"
export CFLAGS+=" -I$KML_INCLUDE"
export LDFLAGS+=" -L$KML_LIB"
```

完整调用契约见 [source-migration-scan.md](../../source-migration-scan.md) 4.2.5.1。

**命令退出码**：

| 退出码 | 含义 |
|-------|------|
| 0 | 成功 |
| 1 | 参数/环境校验失败（`WORK_DIR` 未设置、缺少 `wget`/`unzip`/`find` 或 RPM 安装工具） |
| 2 | 下载失败或文件不完整（主+兜底链路重试后仍失败） |
| 3 | 解压失败（仅 zip 链路） |
| 4 | 解压后未找到 RPM 包 |
| 5 | RPM 安装失败 |
| 6 | 安装后验证失败（未找到 `kblas.h`/`klapack.h`/`libkblas.so`/`libklapack_full.so`） |
| 7 | 路径持久化写入失败 |

失败时按退出码定位问题：检查网络（2）、zip 完整性（3）、包结构（4）、RPM 依赖（5）、安装路径（6）、磁盘/权限（7）。

> **默认安装路径**：BoostKit KML RPM 通常安装至 `/usr/local/kml/`（头文件 `/usr/local/kml/include/kblas.h`，库在按线程模型分的子目录，见下方 B.2）；oepkgs 兜底链路装入系统目录（`/usr/include`、`/usr/lib64`），此时 `KML_ROOT` 退化为 `/usr`，以 `kml_path.txt` 实际输出为准。

---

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

> **注意**：`-lkml_blas`/`-lkml_lapack` 不是有效链接名（`libkml_blas.so` 不存在），链接名以 `-lkblas`/`-lklapack_full` 为准。服务库**头文件与库文件命名不对称**：头文件为 `kml_service.h`（官方部分文档误写为 `kservice.h`，以目标机 `$KML_INCLUDE` 实际为准），但链接名**仍是 `-lkservice`**（`libkml_service.so` 不存在），不得从头文件名推断链接名。

## B.1.1 备选：KML_RT 运行时动态库（单一链接）

KML 提供 KML_RT 运行时动态库（`-lkml_rt`），机制上对应 MKL 的 `mkl_rt` 单一动态库，可免于按子库选组合：

```bash
gcc main.c -o main -I /usr/local/kml/include -L /usr/local/kml/lib -lkml_rt
```

**适用条件与注意事项**：

1. **不是 MKL 兼容层**：KML_RT 提供的是 KML 函数符号，源码须先完成函数名/参数改写（头文件仍用各库头文件如 `kblas.h`）。仅把 `-lmkl_rt` 换成 `-lkml_rt` 而不改代码会链接失败。
2. **覆盖范围**：BLAS、SPBLAS、FFT（含 omp/mpi 变体）、CONV、VSL、EIGENSOLVER、SOLVER（单机/集群）、LAPACK、SCALAPACK、IPL；**不含 VML/SVML/MATH**（仍需单独链 `-lkvml`/`-lksvml`/`-lkm`）。
3. **版本选择靠环境变量**（运行时，默认值）：`KML_BLAS_TYPE` 默认 pthread（可选 nolocking/locking/omp）、`KML_SPBLAS_TYPE` 默认 single（可选 multi）、`KML_FFT_TYPE` 默认常规（可选 omp/mpi）、`KML_IPL_TYPE` 默认非 omp。例如 `export KML_BLAS_TYPE=omp`。
4. **LAPACK/SCALAPACK/EIGENSOLVER/IPL 依赖**：经 KML_RT 使用这四类函数时，KML 安装目录须包含 `libklapack_full.so`（IPL）与 `libkscalapack_full.so`（HPCKit 安装默认包含），且需 `export KML_BLAS_TYPE=omp`。

## B.2 微架构与线程变体目录选择

KML 库文件按**发行渠道**分两种目录布局，`-L` 须指向具体变体子目录（**以安装产物 `find` 结果为准**，install-kml 输出的 `KML_LIB` 已含正确子目录）：

**BoostKit RPM 布局**（默认 `/usr/local/kml`，按线程模型分目录）：

```text
/usr/local/kml/lib/
├── kblas/{locking,nolocking,omp,pthread}/    # BLAS：线程安全策略/线程后缀
├── kvml/{multi,single}/                       # VML：多线程/单线程
└── kspblas/{multi,single}/                    # SPBLAS：多线程/单线程
```

**HPCKit 布局**（`$KMLROOT`，按目标微架构分目录）：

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

> 其余子库无 `mkl_set_num_threads` 全局对应：**FFT** 用 `kml_fft_init_threads()` + `kml_fft_plan_with_nthreads(n)`（迁移指南映射，详见 [structural-rewrite/fft.md](./structural-rewrite/fft.md)）；**VML** 无线程设置函数，单/多线程能力由链接库版本路径 `.../kvml/single|multi` 决定（见上方 B.2 目录布局）；**LAPACK** 开发指南无线程函数章节，并行能力随所链接的多线程 KML_BLAS（`.../kblas/multi`）提供。KML_BLAS 亦支持环境变量 `BLAS_NUM_THREADS=4` / `OMP_NUM_THREADS=4`（两者同设时 `BLAS_NUM_THREADS` 优先）。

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
    # 优先读环境变量（install-kml 输出或 HPCKit setvars.sh 已导出）
    set(KML_ROOT "$ENV{KMLROOT}")
    include_directories(${KML_ROOT}/include)
    link_directories(${KML_ROOT}/lib/neon)   # 微架构选择见 B.2
    target_link_libraries(${TARGET_NAME} kblas klapack_full kservice)
else()
    target_link_libraries(${TARGET_NAME} mkl_rt)  # x86 保留 MKL
endif()
```

`find_package` 失败时的自定义 FindKML 模块片段：

```cmake
SET(KML_BLAS_INCLUDE_SEARCH_PATHS $ENV{KMLROOT}/include)
SET(KML_BLAS_LIB_SEARCH_PATHS $ENV{KMLROOT}/lib/sme/kblas/multi/)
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
