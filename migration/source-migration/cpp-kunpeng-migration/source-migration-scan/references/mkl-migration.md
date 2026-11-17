# Intel MKL 函数替换案例

> **做什么**：将 Intel MKL（Math Kernel Library）函数（如 `cblas_sgemm`）替换为 aarch64 平台等价的数学库函数（KML 或 OpenBLAS）（修改级别 `Rule`，必须）。
>
> **扩展参考**：本文聚焦 BLAS/LAPACK 链接替换。MKL 全部子库（VML/SPBLAS/FFT/SOLVER/PARDISO/SCALAPACK）及开源数学库（OpenBLAS/FFTW/PETSc/MUMPs/HYPRE/LIBM）迁移到鲲鹏 KML 的完整映射规则与可复制 before/after 案例已按规则类型分级沉淀于 [kml/](./kml/index.md) 目录，按需加载对应文件。

## 输入 / 输出契约

| 方向 | 项 | 说明 |
|------|----|------|
| 输入 | DevKit 报告条目 | `PortingCategory.INVALID_CATEGORY` + 文件路径 + 行号 + MKL 函数名 |
| 输入 | `MKL_STRATEGY` | 阶段 2 用户决策（`kml` / `openblas` / `disable`） |
| 输出 | 源码 + 构建系统修改 | 头文件按架构切换；链接库替换为 KML 或 OpenBLAS |

## 替代方案选择

| `MKL_STRATEGY` | 数学库 | 安装方式 | 链接库 |
|----------------|--------|---------|--------|
| `kml` | 鲲鹏 KML（Kunpeng Math Library） | `install-kml` 自动安装（BoostKit KML RPM，见下方「KML 安装」与 [source-migration-scan.md](../source-migration-scan.md) 4.2.5.1） | BLAS：`-lkblas`；含 LAPACK：`-lklapack_full -lkblas -lkservice` |
| `openblas` | 开源 OpenBLAS | dnf/apt/源码编译 | `-lopenblas` |
| `disable` | — | 整体禁用该模块 | — |

> **核心结论**：KML 与 OpenBLAS 均实现了标准 CBLAS/LAPACK 接口，**函数签名与 Intel MKL 完全相同，无需修改函数调用代码本身**，仅需将头文件切换为 `kblas.h`（KML）或 `cblas.h`（OpenBLAS）并切换链接库。KML 链接名以 `-lkblas`/`-lklapack_full` 为准（`libkml_blas.so` 不存在），完整子库链接名速查见 [kml/build-linking.md](./kml/build-linking.md)。

## KML 安装（`MKL_STRATEGY=kml` 时，先于修改案例执行）

通过 AI Migration Tool 的 KML 安装命令完成下载（主链路 OBS zip，兜底 oepkgs RPM）、解压、安装 RPM 及验证，命令封装了重试、完整性校验、RPM 工具自动选择（dnf > yum > rpm）和路径持久化逻辑：

```bash
"${AI_MIGRATION_DIR}/ai-migration" source-migration install-kml --work-dir "$WORK_DIR"
```

> **命令输出**：
> - stdout 打印 `KML_ROOT=<路径>`、`KML_INCLUDE=<路径>` 与 `KML_LIB=<路径>`
> - 路径同时写入 `$WORK_DIR/reports/kml_path.txt`，供后续编译选项使用
>
> **命令退出码**：
>
> | 退出码 | 含义 |
> |-------|------|
> | 0 | 成功 |
> | 1 | 参数/环境校验失败（`WORK_DIR` 未设置、缺少 `wget`/`unzip`/`find` 或 RPM 安装工具） |
> | 2 | 下载失败或文件不完整（主+兜底链路重试后仍失败） |
> | 3 | 解压失败（仅 zip 链路） |
> | 4 | 解压后未找到 RPM 包 |
> | 5 | RPM 安装失败 |
> | 6 | 安装后验证失败（未找到 `kblas.h`/`klapack.h`/`libkblas.so`/`libklapack_full.so`） |
> | 7 | 路径持久化写入失败 |
>
> 失败时按退出码定位问题：检查网络（2）、zip 完整性（3）、包结构（4）、RPM 依赖（5）、安装路径（6）、磁盘/权限（7）。

安装成功后读取路径（供案例 3 的 `-I`/`-L` 使用）：

```bash
source "$WORK_DIR/reports/kml_path.txt"
export KML_ROOT KML_INCLUDE KML_LIB
echo "KML_ROOT=$KML_ROOT KML_INCLUDE=$KML_INCLUDE KML_LIB=$KML_LIB"
```

> **默认安装路径**：BoostKit KML RPM 通常安装至 `/usr/local/kml/`（头文件 `/usr/local/kml/include/kblas.h`，库在按线程模型分的子目录，见 [kml/build-linking.md](./kml/build-linking.md)）；oepkgs 兜底链路装入系统目录（`/usr/include`、`/usr/lib64`），此时 `KML_ROOT` 退化为 `/usr`，以 `kml_path.txt` 实际输出为准。

## 修改案例

### 案例 1：头文件引用修改

```cpp
// 修改后（aarch64 切换头文件，x86 保留 MKL）
#if defined(__aarch64__)
#include "kblas.h"       // KML；OpenBLAS 场景改为 #include "cblas.h"
#else
#include "mkl.h"         // 原始代码引用 mkl.h / mkl_cblas.h，x86 侧不动
#endif
```

> mkl.h 多头文件拆分（mkl_spblas.h/mkl_dfti.h 等）与双架构完整模板，见 [kml/headers-types.md](./kml/headers-types.md) A 案例。

### 案例 2：MKL 函数 API 兼容（无需改代码）

| Intel MKL 函数 | 说明 | KML 替换（`MKL_STRATEGY=kml`） | OpenBLAS 替换（`MKL_STRATEGY=openblas`） | 是否需改代码 |
|---------------|------|---------|---------|------------|
| `cblas_sgemm` | 单精度矩阵乘（BLAS Level 3） | `cblas_sgemm`（KML） | `cblas_sgemm`（OpenBLAS） | 否，仅切换链接库 |
| `cblas_dgemm` | 双精度矩阵乘（BLAS Level 3） | `cblas_dgemm`（KML） | `cblas_dgemm`（OpenBLAS） | 否，仅切换链接库 |
| `cblas_cgemm` | 复数单精度矩阵乘 | `cblas_cgemm`（KML） | `cblas_cgemm`（OpenBLAS） | 否，仅切换链接库 |
| `cblas_zgemm` | 复数双精度矩阵乘 | `cblas_zgemm`（KML） | `cblas_zgemm`（OpenBLAS） | 否，仅切换链接库 |
| `cblas_sgemv` | 单精度矩阵向量乘 | `cblas_sgemv`（KML） | `cblas_sgemv`（OpenBLAS） | 否，仅切换链接库 |
| `cblas_dgemv` | 双精度矩阵向量乘 | `cblas_dgemv`（KML） | `cblas_dgemv`（OpenBLAS） | 否，仅切换链接库 |
| `LAPACKE_sgetrf` | LU 分解 | `dgetrf_`（Fortran 接口，C 调用加下划线+指针参数；**KML 不内置 LAPACKE**，详见 [kml/special-cases.md](./kml/special-cases.md)，或自编 Netlib LAPACKE） | `LAPACKE_sgetrf`（OpenBLAS，链接 `-llapacke`） | KML 路径需改调用方式；OpenBLAS 路径仅切换链接库 |

### 案例 3：构建系统链接修改（按 MKL_STRATEGY 二选一）

#### （a）`MKL_STRATEGY=kml`：链接 KML

```cmake
if(CMAKE_SYSTEM_PROCESSOR STREQUAL "aarch64")
    # 链接 KML
    include_directories(/usr/local/kml/include/)
    link_directories(/usr/local/kml/lib/)
    target_link_libraries(${TARGET_NAME} kblas klapack_full kservice)
else()
    target_link_libraries(${TARGET_NAME} mkl_rt)   # x86 保留 MKL 链接（不修改）
endif()
```

> Bazel（`--linkopt`）与 Make（`patsubst -lmkl%` 剔除后追加）模板、OpenBLAS 路径全套模板，见 [kml/build-linking.md](./kml/build-linking.md) B 案例。

#### （b）`MKL_STRATEGY=openblas`：链接 OpenBLAS

OpenBLAS 链接即 `-lopenblas`（包管理器安装可省略 `-I/-L`），CMake 用 `find_package(OpenBLAS REQUIRED)`；三构建系统完整模板见 [kml/build-linking.md](./kml/build-linking.md) B 案例。

## MKL 专有扩展接口处理

> **注意**：若代码中使用了 MKL 专有扩展接口（如 `mkl_malloc`、`mkl_set_num_threads` 等），则需要额外处理：

| MKL 专有扩展 | 替代方案 |
|-------------|---------|
| `mkl_malloc` | `aligned_alloc`（C11 标准） |
| `mkl_set_num_threads` | KML 无全局接口，按库拆分：BLAS 用 `BlasSetNumThreads`（kblas.h）/ SPBLAS 用 `kml_set_thread_num`（kspblas.h） |
| `mkl_get_version_string` | 自行实现版本号获取 |
| `mkl_free` | `free`（标准库） |

> 完整专有扩展替换说明（含 `mkl_malloc` 参数顺序陷阱、`MKL_INT`/`MKL_Complex` 类型、线程/内存服务族）见白名单 `migration/cc_mkl_kml.json` 对应条目的 description；`mkl.h` 拆分与双架构模板见 [kml/headers-types.md](./kml/headers-types.md)。

## 执行流程

1. **定位**：使用文件读取工具跳转到 DevKit 报告中的行号
2. **应用案例 1**：头文件用架构宏切换
3. **无需修改函数调用**：参考案例 2，仅切换链接库
4. **按 `MKL_STRATEGY` 应用案例 3**：KML 或 OpenBLAS 对应构建系统配置
5. **检查 MKL 专有扩展**：若代码使用 `mkl_malloc` 等扩展，按上表替换
6. **验证**：双架构编译通过（参考 [source-migration-scan.md](../source-migration-scan.md) 4.3 节）

## 失败处置

| 现象 | 处置 |
|------|------|
| 链接报 `undefined reference to cblas_sgemm` | 确认 `-L` 路径正确；KML 检查 `libkblas.so` 是否安装（注意链接名是 `-lkblas`，不是 `-lkml_blas`）；OpenBLAS 检查 `libopenblas.so` |
| KML 头文件找不到 | 检查「KML 安装」节是否执行成功（exit 0 且 `kml_path.txt` 已生成）；KML 头文件为 `kblas.h`，默认路径 `/usr/local/kml/include/` |
| OpenBLAS 头文件找不到 | 包管理器安装路径通常在 `/usr/include/aarch64-linux-gnu/`；源码安装则在 `/usr/local/openblas/include/` |
| x86 侧编译报 `cblas_sgemm` 未定义 | 检查 `__aarch64__` 分支是否正确隔离，x86 侧应仍链接 `-lmkl_rt` |
| 使用了 `mkl_malloc` 等专有扩展 | 参考「MKL 专有扩展接口处理」表手动替换 |
