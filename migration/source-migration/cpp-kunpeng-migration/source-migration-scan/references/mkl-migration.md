# Intel MKL 迁移（策略选择与失败处置）

> **做什么**：将 Intel MKL（Math Kernel Library）函数（如 `cblas_sgemm`）替换为 aarch64 平台等价的数学库函数（KML 或 OpenBLAS）（修改级别 `Rule`，必须）。
>
> MKL 全部子库及开源数学库（FFTW/PETSc/MUMPs/HYPRE/LIBM 等）的映射规则与 before/after 案例见 [kml/index.md](./kml/index.md)，按需加载对应文件。

## 输入 / 输出契约

| 方向 | 项 | 说明 |
|------|----|------|
| 输入 | DevKit 报告条目 | `PortingCategory.INVALID_CATEGORY` + 文件路径 + 行号 + MKL 函数名 |
| 输入 | `MKL_STRATEGY` | 阶段 2 用户决策（`kml` / `openblas` / `disable`） |
| 输出 | 源码 + 构建系统修改 | 头文件按架构切换；链接库替换为 KML 或 OpenBLAS |

## 替代方案选择

| `MKL_STRATEGY` | 数学库 | 链接库 |
|----------------|--------|--------|
| `kml` | 鲲鹏 KML（Kunpeng Math Library） | BLAS：`-lkblas`；含 LAPACK：`-lklapack_full -lkblas -lkservice` |
| `openblas` | 开源 OpenBLAS | `-lopenblas` |
| `disable` | — | 整体禁用该模块 |

> 替换前置条件：`source "$WORK_DIR/reports/kml_path.txt"` 加载路径三键（KML 安装见主流程 [source-migration-scan.md 4.2.5.1](../source-migration-scan.md)），校验 `$KML_INCLUDE/kblas.h` 与 `$KML_LIB/libkblas.so` 可访问；OpenBLAS 头文件路径见「失败处置」。
>
> KML 与 OpenBLAS 均实现标准 CBLAS/LAPACK 接口，**函数签名与 Intel MKL 完全相同，无需修改函数调用代码**，仅需将头文件切换为 `kblas.h`（KML）或 `cblas.h`（OpenBLAS）并切换链接库；MKL 专有扩展接口（`mkl_malloc`/`mkl_set_num_threads` 等）无同名 KML 对应，其改写规则与链接名速查经 [kml/index.md](./kml/index.md) 路由到对应子文件。

## 失败处置

常见链接/头文件/宏隔离失败现象的处置见 [kml/index.md](./kml/index.md)「执行流程与失败处置」。OpenBLAS 头文件路径：包管理器安装在 `/usr/include/aarch64-linux-gnu/`，源码安装在 `/usr/local/openblas/include/`；链接报 `undefined reference to mkl_*` 说明专有扩展漏替换或只改了一端，按其「迁移总映射表」加载的改写规则成对补齐。
