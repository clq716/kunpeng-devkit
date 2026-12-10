# 编译器环境与已知约束

## 1. GNU Fortran（默认目标）

- 推荐 GCC 10.3+ / GFortran 12+（openEuler 22.03/24.03 自带）。
- GCC 10 起实参/虚参不匹配默认为硬错误；禁止未经确认默认添加 `-fallow-argument-mismatch`。
- gfortran 前端默认 `-ffp-contract=fast` 且 `-std=f2018` 不会关闭，要求严格数值一致时需显式 `-ffp-contract=off`。

## 2. 毕昇编译器（可选目标）

- 毕昇 Fortran 基于 classic Flang（`flang1 + flang2`），提供 `-fIntel-compatibility`、`-fallow-argument-kind-mismatch`、`-fno-fortran-main` 与 `-convert big_endian|little_endian|swap|native`。
- 在 `-fdefault-real-8` 下双精度特定名函数（如 `dacos`）不会自动升格，应改用泛型名（`acos`）。
- 使用 `omp atomic` 或 128 位浮点时，若系统 `libgcc` 低于 GCC 10.3.0，需补充 `--rtlib=compiler-rt`。
- 禁止用户函数或过程以 `bs_f90` 开头命名，否则会触发编译器内部错误（ICE）。
