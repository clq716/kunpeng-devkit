# Fortran/C 混合编程 ABI 迁移

Windows Intel Fortran 与 Linux openEuler `gfortran`/毕昇 `flang` 在符号命名、字符串传参和整数宽度上存在三处硬差异。

## 1. 常见差异点

1. 符号名修饰：Windows `ifort` 默认全大写无下划线（`MYFUNC`），Linux `gfortran` 默认全小写加尾部下划线（`myfunc_`）。
2. 隐藏字符串长度位置：Windows `ifort` 将隐藏长度放在每个 `CHARACTER` 参数紧后方，Linux `gfortran` 将全部隐藏长度依次放在参数列表末尾，且宽度为 `size_t`。
3. 整数宽度：Windows x64 为 LLP64（C `long` 占 32 位），openEuler ARM64 为 LP64（C `long` 占 64 位）。

## 2. 标准改写方法（`ISO_C_BINDING`）

- 正例（Good）：去掉 `!DEC$ ATTRIBUTES C, ALIAS` 与手工猜测下划线，使用 Fortran 2003 标准 `BIND(C, name='...')` 配合 `USE, INTRINSIC :: ISO_C_BINDING`（`c_int`、`c_long`、`c_double`、`c_char`），字符串以 `character(kind=c_char)` 数组加显式长度参数或 `c_null_char` 结尾传递。
- 反例（Bad）：在 Linux C 侧硬编码大写符号名，或继续依赖未声明的隐藏字符串长度顺序。
