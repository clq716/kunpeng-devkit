# Intel MKL 迁移（策略选择与专有扩展）

> **做什么**：将 Intel MKL（Math Kernel Library）函数（如 `cblas_sgemm`）替换为 aarch64 平台等价的数学库函数（KML 或 OpenBLAS）（修改级别 `Rule`，必须）。
>
> **扩展参考**：本文承载 `MKL_STRATEGY` 策略选择与 MKL 专有扩展接口映射。MKL 全部子库（VML/SPBLAS/FFT/SOLVER/PARDISO/SCALAPACK）及开源数学库（OpenBLAS/FFTW/PETSc/MUMPs/HYPRE/LIBM）迁移到鲲鹏 KML 的完整映射规则与可复制 before/after 案例已按规则类型分级沉淀于 [kml/](./kml/index.md) 目录，按需加载对应文件。

## 输入 / 输出契约

| 方向 | 项 | 说明 |
|------|----|------|
| 输入 | DevKit 报告条目 | `PortingCategory.INVALID_CATEGORY` + 文件路径 + 行号 + MKL 函数名 |
| 输入 | `MKL_STRATEGY` | 阶段 2 用户决策（`kml` / `openblas` / `disable`） |
| 输出 | 源码 + 构建系统修改 | 头文件按架构切换；链接库替换为 KML 或 OpenBLAS |

## 替代方案选择

| `MKL_STRATEGY` | 数学库 | 安装方式 | 链接库 |
|----------------|--------|---------|--------|
| `kml` | 鲲鹏 KML（Kunpeng Math Library） | `install-kml` 自动安装（BoostKit KML RPM，安装与退出码见 [kml/build-linking.md](./kml/build-linking.md)「KML 安装（BoostKit RPM 渠道）」节与 [source-migration-scan.md](../source-migration-scan.md) 4.2.5.1） | BLAS：`-lkblas`；含 LAPACK：`-lklapack_full -lkblas -lkservice` |
| `openblas` | 开源 OpenBLAS | dnf/apt/源码编译 | `-lopenblas` |
| `disable` | — | 整体禁用该模块 | — |

> **核心结论**：KML 与 OpenBLAS 均实现了标准 CBLAS/LAPACK 接口，**函数签名与 Intel MKL 完全相同，无需修改函数调用代码本身**，仅需将头文件切换为 `kblas.h`（KML）或 `cblas.h`（OpenBLAS）并切换链接库。KML 链接名以 `-lkblas`/`-lklapack_full` 为准（`libkml_blas.so` 不存在），完整子库链接名速查见 [kml/build-linking.md](./kml/build-linking.md)。

## MKL 专有扩展接口处理

> **注意**：若代码中使用了 MKL 专有扩展接口（如 `mkl_malloc`、`mkl_set_num_threads` 等），则需要额外处理：

| MKL 专有扩展 | 替代方案（索引层；代码级改写手册按指向加载） |
|-------------|---------|
| `mkl_malloc` | `aligned_alloc`（C11；**变形替换**：参数顺序相反、size 须为 alignment 整数倍；完整 before/after 与成对/配对约束见 [kml/special-cases.md](./kml/special-cases.md)「MKL 内存管理族变形替换」节） |
| `mkl_set_num_threads` | KML 无全局接口，按库拆分：BLAS 用 `BlasSetNumThreads`（kblas.h）/ SPBLAS 用 `kml_set_thread_num`（kspblas.h）；完整替换示例、FFT/VML/LAPACK 线程能力差异与 `BLAS_NUM_THREADS` 环境变量见 [kml/build-linking.md](./kml/build-linking.md) B.2.1「线程数设置」节 |
| `mkl_get_version_string` | KML 无单一全局接口，按库拆分：`KBLASGetVersion`/`KSPBLASGetVersion`/`KVMLGetVersion`/`KFFTGetVersion` 等结构体返回（kblas.h/kspblas.h 等），字符串需自行拼接 |
| `mkl_free` | `free`（标准库；与分配端成对，约束见 [kml/special-cases.md](./kml/special-cases.md)「MKL 内存管理族变形替换」节） |
| `mkl_calloc` | `aligned_alloc` + `memset` 清零（**变形替换**，见 [kml/special-cases.md](./kml/special-cases.md)「MKL 内存管理族变形替换」节） |
| `mkl_realloc` | `aligned_alloc` + `memcpy` + `free` 旧块三步组合（**变形替换**，见 [kml/special-cases.md](./kml/special-cases.md)「MKL 内存管理族变形替换」节） |
| `mkl_free_buffers` / `mkl_mem_stat` | KML 无对应（MKL 内存统计服务），按最小修改原则宏隔离保留（见 [kml/special-cases.md](./kml/special-cases.md)「MKL 内存管理族变形替换」节约束） |

> **新符号引入门槛**（按目标机可验证证据分档，既不误拦可用方案，也杜绝真幻觉）：
> 1. **官方开发指南收录**的 KML 接口：直接使用，零门槛；
> 2. **头文件有原型但官方指南未收录**（如 `$KML_INCLUDE/kml_service.h` 中的 `KmlAllocate`/`KmlCalloc`/`KmlFree`）：允许在同时满足以下验证后使用——① 目标机头文件原型存在；② 依赖库可链接（如 `-lkservice`）；③ 双架构编译通过。使用时须在代码注释或迁移记录中标注"未文档化接口，KML 升级时复核"。本表推荐路径仍为 `aligned_alloc`/`free`，第 2 档接口仅在验证通过时作为签名更优的替代，且分配/释放不得与标准库交叉配对；
> 3. **头文件与 C 标准库均无原型**的符号：一律禁止引入，视为幻觉接口，回退按本表重做。

> 落地前逐条读取 DevKit 扫描报告对应条目的 description（含 `mkl_malloc` 参数顺序陷阱、`MKL_INT`/`MKL_Complex` 类型、线程/内存服务族）；替换以上表为准，表外符号按「新符号引入门槛」分档处理；`mkl.h` 拆分与双架构模板见 [kml/headers-types.md](./kml/headers-types.md)。

## 失败处置

常见链接/头文件/宏隔离失败现象的处置见 [kml/process.md](./kml/process.md)「失败处置」与 [kml/build-linking.md](./kml/build-linking.md) B.2/B.5。本文兜底提醒：OpenBLAS 头文件路径包管理器安装在 `/usr/include/aarch64-linux-gnu/`，源码安装在 `/usr/local/openblas/include/`；链接报 `undefined reference to mkl_*` 说明专有扩展漏替换或只改了一端，按上方专有扩展表成对补齐（4.3.3 残留检查会捕获）。
