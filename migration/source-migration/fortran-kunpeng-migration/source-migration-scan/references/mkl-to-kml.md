# MKL 到 KML 与 MPI 迁移指南

## 1. MKL 子域可替换矩阵

| MKL 域 | 鲲鹏 KML 替代库 | 注意事项 |
| :--- | :--- | :--- |
| BLAS | `-lkblas` | `libkblas.so` 分 `pthread`/`omp`/`locking`/`nolocking` 版本，靠 `LD_LIBRARY_PATH` 顺序选择 |
| LAPACK | `-lklapack_full -lkblas` | 默认 `libklapack.so` 仅含优化子集，需用官方脚本基于 Netlib LAPACK 生成 `_full` 完整版 |
| ScaLAPACK | `-lkscalapack_full -lklapack_full -lkblas` | 同样需生成完整版 `libkscalapack_full.so` |
| VML | `-lkvml` | 接口仅函数名大小写差异 |
| DFTI（MKL FFT） | FFTW3 或 KML_FFT | `DftiCopyDescriptor`、`DftiGetValue`、`DftiErrorClass`、`DftiErrorMessage` 无对应，需改源码 |
| PARDISO / SPBLAS / VSL | KML_DSS / KML_SPBLAS / KML_VSL 或开源替代 | API 不直接兼容，需按调用点改造源码 |

## 2. MPI 与 OpenMP 适配

- 从 `mpif.h` 迁移时优先排查实参类型不匹配，条件允许时升级为 `USE mpi_f08`。
- `I_MPI_*` 环境变量映射为 OpenMPI/HMPI 参数（如 `I_MPI_PIN` → `mpirun --bind-to core`），`KMP_AFFINITY` → `OMP_PROC_BIND` 与 `OMP_PLACES`，`KMP_STACKSIZE` → `OMP_STACKSIZE`。
- 遵循单编译器族原则：MPI Fortran 接口库必须与主工程采用同一编译器族编译。
