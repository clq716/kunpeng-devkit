# 数值不一致五步排查协议

阶段 5 `numeric_compare.py` 报出超出 `rtol`/`atol` 容差时，按以下固定顺序逐层剥离根因，禁止直接放宽容差。

## 第 1 步：快速数学与融合乘加隔离

1. 确认构建参数未含 `-ffast-math`、`-Ofast`、`-funsafe-math-optimizations`。
2. 确认已显式加入 `-ffp-contract=off`（`gfortran` 默认 `-ffp-contract=fast` 且 `-std=f2018` 不会关闭）。
3. 若使用 KML，临时切换参考 Netlib BLAS/LAPACK 对照，排除矩阵分块求和顺序差异。

## 第 2 步：未初始化对拍与运行期诊断

1. 零初始化对拍：用 `-finit-local-zero -fno-automatic` 与 `-finit-real=snan -finit-integer=-999999` 分别编译运行对照。只要两版结果不同，即可确认源码存在未初始化或隐式 `SAVE` 依赖，先修源码初始化（禁止偷偷保留 `-finit-local-zero`）。
2. 全量运行期与拷贝诊断重编：
   ```bash
   -O0 -g -fcheck=all -fbacktrace -ffpe-trap=invalid,zero,overflow -finit-real=snan -Wuninitialized -Warray-temporaries
   ```
   同时检查越界、NaN/Inf、数组临时副本告警与直接访问 `RECL` 单位（`4` 字节字 vs `1` 字节）。

## 第 3 步：数组拷贝与重分配语义核对

排查派生类型 `POINTER` 成员浅拷贝赋值、非连续切片传参的 copy-in/copy-out，以及临时加 `-fno-realloc-lhs` 验证是否存在左侧 `ALLOCATABLE` 重分配差异。

## 第 4 步：两段式平台隔离

若有 x86 基准环境，拆成两段对照：`x86 Intel` vs `x86 gfortran`（剥离编译器方言与隐含契约差异），再对比 `x86 gfortran` vs `鲲鹏 gfortran`（剥离架构、libc 超越函数 ULP 与并行归约顺序）。

## 第 5 步：精度分析工具介入与结论登记

前四步仍未定位时，按 [precision-analyzer.md](../sourcecode-build-verify/references/precision-analyzer.md) 追踪形状已知的 `REAL`/`COMPLEX` 变量；确属病态算法或不可消除的并行归约差异时，留存完整实验证据交用户确认。
