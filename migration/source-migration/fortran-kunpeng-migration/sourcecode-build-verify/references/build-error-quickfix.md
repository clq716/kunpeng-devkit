# Fortran 编译与链接常见报错速查

| 报错关键词 | 常见根因 | 推荐修法 |
| :--- | :--- | :--- |
| `Type mismatch between actual argument` / `Rank mismatch` | GCC 10+ 严格实参/虚参校验 | 修正参数类型或补显式 `INTERFACE`；确需兼容时经用户确认登记 `-fallow-argument-mismatch` waiver |
| `Fatal Error: Cannot read module file` / `compiled with a different version` | 违反单编译器族原则，混用不同编译器产出的 `.mod` | 用当前目标编译器重编 MPI/HDF5/NetCDF/FFTW 并清理残留 `.mod` |
| `Old-style type declaration REAL*10 not supported` | ARM64 不支持 x87 80 位扩展浮点 | 阶段 3 确认后改 `REAL(REAL128)`（软浮点）或确认容差改 `REAL64` |
| `Syntax error` 且行长靠近 72 列 | 固定格式代码超出 72 列被截断 | 按第 6 列续行符折行，或经确认登记 `-ffixed-line-length-none` |
| `undefined reference to 'xxx_'` | C/Fortran 混编符号下划线或大小写不一致 | 改用标准 `BIND(C, name='...')` |
| `Invalid character in name` / 奇怪中文注释报错 | Windows GBK 编码或 UTF-8 BOM 未转换 | 执行 `encoding_eol_prep.py --apply` |
| `Program received signal SIGSEGV`（大数组局部变量） | 原工程依赖 Intel `/heap-arrays` 把自动数组放堆上 | 提高 `ulimit -s unlimited` / `OMP_STACKSIZE`、加 `-fmax-stack-var-size` 或改 `ALLOCATABLE` |
| 毕昇链接 `omp atomic` 或 128 位浮点失败 | 系统 `libgcc` 版本低于 10.3.0 | 链接参数补充 `--rtlib=compiler-rt` |
