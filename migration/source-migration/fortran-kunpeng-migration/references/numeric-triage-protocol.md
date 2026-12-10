# 数值不一致四步排查协议

阶段 5 `numeric_compare.py` 报出超出 `rtol`/`atol` 容差时，按以下固定顺序排查，禁止直接放宽容差掩盖问题。

## 第 1 步：快速数学与融合乘加隔离

1. 确认构建参数未含 `-ffast-math`、`-Ofast`、`-funsafe-math-optimizations`。
2. 确认已显式加入 `-ffp-contract=off`（`gfortran` 默认 `-ffp-contract=fast` 且 `-std=f2018` 不会关闭）。
3. 若使用 KML，临时切换参考 Netlib BLAS/LAPACK 重跑对照，区分是否为矩阵分块求和顺序引起的正常 ULP 差异。

## 第 2 步：运行期未定义行为排查

使用严格诊断配置重编并运行复现：

```bash
-O0 -g -fcheck=all -fbacktrace -ffpe-trap=invalid,zero,overflow -finit-real=snan -finit-integer=-999999
```

优先捕获未初始化局部变量（`-finit-real=snan`）、数组越界、栈溢出与除零/无效浮点操作。

## 第 3 步：两段式平台隔离

若可访问 x86 基准环境，将差异拆成两段定位：
1. `x86 Intel` 对照 `x86 gfortran`：隔离编译器方言（如 `.TRUE.` 存储值、`RECL` 单位、未初始化默认清零、格式读宽度）与运行库差异。
2. `x86 gfortran` 对照 `鲲鹏 gfortran`：隔离架构差异、glibc 超越函数 ULP 差异、非正规数处理与 OpenMP/MPI 并行归约顺序。

## 第 4 步：精度分析工具介入与结论登记

前三步仍未定位时，按 [precision-analyzer.md](../sourcecode-build-verify/references/precision-analyzer.md) 使用鲲鹏计算精度分析工具追踪形状已知的 `REAL`/`COMPLEX` 变量；确属病态算法或不可避免的并行归约差异时，留存完整对比日志交用户确认。
