# 头文件与编译选项替换规则索引

> **做什么**：聚合本 Skill 全部"头文件替换 + C/C++ 编译选项替换"规则，形成单一检索入口；按本文定位规则类别后，跳转锚点文档获取完整模板与失败处置。
>
> **决策维度**：DevKit 扫描分类（`PortingCategory`）× 阶段 2 用户决策（`AVX_STRATEGY` / `MKL_STRATEGY`）× 修改级别（Rule 必须 / Suggestion 建议）。
>
> **规则链闭环**：检测（[source-migration-scan.md](../source-migration-scan.md) 4.1 DevKit 扫描）→ 决策（4.2.0-prelude AVX/MKL 替代策略）→ 头文件替换（本文 §2）→ 编译选项替换（本文 §3）→ 验证（4.3 双架构编译）。

## 1. 规则总览

| # | 规则类别 | 触发条件 | 级别 | 要点 | 详细出处 |
|---|---------|---------|------|------|---------|
| R1 | x86 专属头文件保护 | `ATTRIBUTE` 类型 Rule 条目 | **Rule** | 架构宏包裹 x86 头，鲲鹏侧按 `AVX_STRATEGY` 引入替代头 | [x86-header-migration.md](./x86-header-migration.md) |
| R2 | MKL 聚合头拆分 | `INVALID_CATEGORY`（MKL 函数）+ `MKL_STRATEGY=kml` | **Rule** | `mkl.h` 按函数族拆为 KML 多头（多引无碍、漏引必错） | [kml/headers-types.md](./kml/headers-types.md) |
| R3 | 移除 x86 AVX/SSE 编译选项 | `COMPILER_OPTION`（`-mavx`/`-msse*` 等） | **Rule** | aarch64 构建段移除全部 x86 指令集选项 | [build-system-flags.md](./build-system-flags.md) |
| R4 | avx2ki 链接选项 | `INTRINSICS_LIBRARY`/`INTRINSICS` Rule 条目 + `AVX_STRATEGY=ksl` | **Rule** | `-I/-L/-lavx2ki -lm`；`neon` 策略不添加链接 | [build-system-flags.md](./build-system-flags.md) |
| R5 | 基础兼容选项 | 所有场景 | Suggestion | `-fsigned-char` / `-march=armv8.5-a` / `-Werror=conversion` | [build-system-flags.md](./build-system-flags.md) |
| R6 | KML 链接选项 | `MKL_STRATEGY=kml` | **Rule** | 按子库选链接组合，`-L` 指向变体子目录 | [kml/build-linking.md](./kml/build-linking.md) |

## 2. 头文件替换规则

### 2.1 x86 专属头文件（R1，Rule 级别）

| x86 头文件 | 说明 | 替代（`AVX_STRATEGY=ksl`） | 替代（`AVX_STRATEGY=neon`） |
|-----------|------|--------------------------|---------------------------|
| `<immintrin.h>` | AVX/AVX2 intrinsics | `<avx2ki.h>`（`_mm*` 调用免改） | `<arm_neon.h>` + 手写 NEON |
| `<mmintrin.h>` / `<xmmintrin.h>` | MMX / SSE | `<avx2ki.h>` | `<arm_neon.h>` + 手写 NEON |
| `<emmintrin.h>` | SSE2 | `<avx2ki.h>` | `<arm_neon.h>` + 手写 NEON |
| `<pmmintrin.h>` | SSE3（含 FTZ/DAZ） | `<avx2ki.h>` | `<arm_neon.h>` + 手写 NEON |
| `<smmintrin.h>` | SSE4.1 | `<avx2ki.h>` | `<arm_neon.h>` + 手写 NEON |
| `<nmmintrin.h>` | SSE4.2（含 CRC32） | `<avx2ki.h>` | `<arm_neon.h>` + 手写 NEON |
| `<cpuid.h>` | CPU 特性检测 | 无直接替代，改系统接口 | 同左 |

修改模式：单 include 用 `#if defined(__x86_64__) || defined(_M_X64)` 包裹 + `#elif defined(__aarch64__)` 分支按策略引入；整文件 x86 SIMD 则文件顶/尾整体保护。完整模板见 [x86-header-migration.md](./x86-header-migration.md)。

### 2.2 MKL 数学库头文件（R2，Rule 级别）

**核心规则**：`mkl.h` 是 MKL 聚合头，KML 无等价聚合头，须按实际调用的函数族逐一引入对应头文件——**多引无碍、漏引必错**。

| MKL 头文件 / 函数族 | 函数前缀示例 | KML 头文件 |
|-------------------|------------|-----------|
| `mkl.h` / `mkl_cblas.h`（CBLAS） | `cblas_sgemm`、`cblas_daxpy` | `kblas.h` |
| `mkl.h` / `mkl_lapack.h`（LAPACK Fortran） | `dgetrf_`、`dpotrf_` | `klapack.h` |
| `mkl_vml.h`（VML） | `vssin`、`vdexp` | `kvml.h` |
| `mkl_dfti.h`（FFT `Dfti*`） | `kml_fft_plan_*` | `kfft.h` |
| `mkl_spblas.h`（稀疏） | `kml_sparse_dcsrgemv` | `kspblas.h` |
| `mkl_pardiso.h`（PARDISO） | `KmlScadssSpd*DI` | `kml_scadss.h` |
| `mkl_rci.h`（迭代求解） | `KmlIssCg*DI` | `kml_iss.h` |
| `mathimf.h`（MATH） | `sin`、`pow` | `km.h`（或标准 `math.h`） |
| `mkl_types.h`（类型定义） | `MKL_INT` 等 | 无单一对应，按类型逐项替换（见下） |

类型定义替换：`MKL_INT`→`int`、`MKL_LONG`→`int64_t`、`MKL_Complex8/16`→`float/double complex`（`stdint.h`）、`DFTI_DESCRIPTOR_HANDLE`→`kml_fft_plan`、`sparse_matrix_t`→无对应（CSR 三元组直传）。

双架构模板：`#if defined(__aarch64__)` 切 KML 头（x86 侧 `#else` 保留 `mkl.h`），并与 §3.2 链接选项配合，否则 undefined reference。完整 before/after 见 [kml/headers-types.md](./kml/headers-types.md)。

## 3. 编译选项替换规则

### 3.1 全局编译选项（R3/R4/R5，`COMPILER_OPTION` 类型）

| 选项操作 | 级别 | 触发条件 | 用途 / 不处理的风险 |
|---------|------|---------|-------------------|
| 移除 `-mavx` `-mavx2` `-mavx512f` `-msse4.1` `-msse4.2` `-msse2` | **Rule** | 所有场景 | 鲲鹏不支持 AVX/SSE；不移除则编译报错 |
| `-I/usr/local/ksl/include/ -L/usr/local/ksl/lib/ -lavx2ki -lm` | **Rule** | `INTRINSICS*` Rule 条目 + `AVX_STRATEGY=ksl` | 链接 avx2ki 兼容层；缺失则编译失败 |
| 引入 `<arm_neon.h>`（无需链接选项） | **Rule** | 同上 + `AVX_STRATEGY=neon` | NEON 头随工具链自带 |
| `-fsigned-char` | Suggestion | 所有场景 | aarch64 char 默认无符号，防比较结果翻转 |
| `-march=armv8.5-a`（不支持降 `armv8-a`，有检测命令） | Suggestion | 所有场景 | 利用鲲鹏指令集 |
| `-Werror=conversion` | Suggestion | 所有场景 | 隐式转换提升为错误，防行为不一致 |

三构建系统移除手法：Bazel 在 `build:linux_aarch64` 段不添加（x86 段隔离）；CMake `string(REPLACE "-mavx2" "" CMAKE_C_FLAGS ...)`；Make `$(filter-out -mavx -mavx2 ...,$(CFLAGS))`。完整模板见 [build-system-flags.md](./build-system-flags.md)。

### 3.2 KML 链接选项（R6，`MKL_STRATEGY=kml`）

MKL 侧通常统一 `-lmkl_rt`，KML 无统一运行时，**按实际使用的子库选择链接组合**：

| 使用场景 | MKL 链接 | KML 链接 |
|---------|---------|---------|
| 仅 BLAS（`cblas_*`） | `-lmkl_rt` | `-lkblas` |
| BLAS + LAPACK | `-lmkl_rt` | `-lklapack_full -lkblas -lkservice` |
| VML / MATH（`v?*`、imf） | `-lmkl_rt` | VML：`-lkvml -lkm`；MATH：`-lkm` |
| SPBLAS（稀疏） | `-lmkl_rt` | `-lkspblas`（部分场景另加 `-lkblas`） |
| FFT | `-lmkl_rt` | `-lkfft`（单精度 `-lkfftf`） |
| ISS 迭代求解器 | `-lmkl_rt` | `-lksolver -lklapack_full -lkservice -lkblas -lstdc++` |
| SCADSS 直接法（PARDISO 场景） | `-lmkl_rt` | `-lkscasolver -lklapack_full -lkservice -lkblas -lstdc++`（需 mpicc） |

> **注意**：`-lkml_blas`/`-lkml_lapack` 不是有效链接名（`libkml_blas.so` 不存在），以 `-lkblas`/`-lklapack_full` 为准。

### 3.3 `-L` 目录与运行期规则（易错点）

- **BoostKit RPM 布局**（默认 `/usr/local/kml`，按线程模型分目录）：`lib/kblas/{locking,nolocking,omp,pthread}`（OpenMP 并行选 omp、串行选 nolocking）、`lib/kvml/{multi,single}`、`lib/kspblas/{multi,single}`
- **HPCKit 布局**（`$KMLROOT`，按微架构分目录）：`lib/{neon,sve512,sme}`
- 运行期需 `export LD_LIBRARY_PATH=<变体子目录>:$LD_LIBRARY_PATH`，否则运行时找不到 `.so`
- install-kml 输出的 `KML_LIB` 已含正确子目录：`source "$WORK_DIR/reports/kml_path.txt"` 后直接 `-I$KML_INCLUDE -L$KML_LIB`；Make 侧用 `$(patsubst -lmkl%,,$(LDFLAGS))` 清除旧 MKL 链接
- Bazel/CMake/Make 完整模板见 [kml/build-linking.md](./kml/build-linking.md)

## 4. Agent 决策流程

1. **读 DevKit 报告分类**：`ATTRIBUTE` → R1；`INTRINSICS`/`INTRINSICS_LIBRARY` → R4（+R1 配合）；`COMPILER_OPTION` → R3/R5；`INVALID_CATEGORY`（MKL 函数）→ R2/R6
2. **读阶段 2 用户决策**：`AVX_STRATEGY`（ksl/neon/disable）决定 R1/R4 分支；`MKL_STRATEGY`（kml/openblas/disable）决定 R2/R6 是否执行
3. **先安装后修改**：`ksl` 策略先走 4.2.0 install-ksl；`kml` 策略先走 4.2.5.1 install-kml（读 `kml_path.txt` 三键）
4. **头文件与链接配套改**：R1/R2 的头文件替换必须与 R4/R6 的链接选项同次提交，避免 undefined reference
5. **验证**：双架构编译通过（[source-migration-scan.md](../source-migration-scan.md) 4.3 节）

## 5. 出处文档清单

| 文档 | 覆盖规则 |
|------|---------|
| [x86-header-migration.md](./x86-header-migration.md) | R1 完整对照表与模板 |
| [kml/](./kml/index.md) 按规则类型分级知识库 | R2 头文件案例（headers-types.md）、R6 链接案例（build-linking.md） |
| [build-system-flags.md](./build-system-flags.md) | R3/R4/R5 完整模板与 `-march` 检测命令 |
| [kml/index.md](./kml/index.md) | MKL 全子库映射与导航（VML/FFT/SOLVER/PARDISO 等） |
| [mkl-migration.md](./mkl-migration.md) | MKL→KML/OpenBLAS 主链路映射与专有扩展接口表（`mkl_malloc`/`mkl_free`/`mkl_set_num_threads` 等）；install-kml 命令契约见 [kml/build-linking.md](./kml/build-linking.md) |
| [intrinsics-migration.md](./intrinsics-migration.md) | R1 后续 `_mm*` 函数级替换（avx2ki/NEON/手动） |
