# 单编译器族原则

Fortran `.mod` 与 `.smod` 模块文件格式在不同编译器族之间以及不同主版本的 GNU Fortran 之间不二进制兼容。

## 硬性要求

1. 主工程选用 `gfortran` 时，所有带 Fortran 接口的依赖库（OpenMPI/HMPI、HDF5、NetCDF-Fortran、FFTW3、LAPACK/ScaLAPACK）必须全部使用同一版本的 `gfortran` 编译。
2. 主工程切换为毕昇 `flang` 时，上述依赖必须全部使用同一版本的毕昇 `flang` 重新编译安装，严禁直接链接系统 `gfortran` 产出的 `hdf5_fortran.mod` 或 `mpi.mod`。
3. 阶段 2 发现系统已有 `.mod` 来自不同编译器时，必须在 `stage_2_pending_items.md` 标出重编要求。
