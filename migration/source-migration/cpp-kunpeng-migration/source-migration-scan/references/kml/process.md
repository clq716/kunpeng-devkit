# Agent 执行流程与失败处置

---

## Agent 执行流程

1. **识别**（[index.md](index.md) MKL 识别）：确认代码使用的数学库类型与子库
2. **查表定位**（[index.md](index.md) 总映射表）：确定目标 KML 子库
3. **按子库规则修改**：
   - BLAS/LAPACK/SCALAPACK/LIBM/VML → 报告直换条目按报告执行，仅改头文件+链接库（VML 函数名小写化）
   - SPBLAS → 函数名映射 + 参数模型核对（[spblas.md](spblas.md)）
   - FFT → 按 plan 模型重写（[fft.md](structural-rewrite/fft.md)）
   - 迭代求解器 → 按接口映射重写（[iss-rci.md](structural-rewrite/iss-rci.md)、[adapters.md](adapters.md)）
   - PARDISO → phase 拆解为阶段函数（[pardiso.md](structural-rewrite/pardiso.md)）
   - FFTW → 前缀替换（报告直换条目）或适配层（[special-cases.md](special-cases.md)）
   - MUMPs/HYPRE → 适配层（[adapters.md](adapters.md)）
4. **构建系统修改**（[build-linking.md](build-linking.md)）：移除 -lmkl*/-lopenblas/-lfftw*，加入 KML 链接
5. **检查专有扩展**：mkl_malloc/MKL_Complex 等参考报告置空条目的 description，以 KML 头文件原型核对为准（参数顺序陷阱、成员访问改写等线索见条目说明）
6. **验证**：双架构编译通过；数值结果与 x86 侧对比（容差内一致）

## 失败处置

| 现象 | 处置 |
|------|------|
| undefined reference to cblas_* | 确认 -lkblas 及 -L 路径（lib/neon、lib/sve512 等子目录） |
| 找不到 kblas.h/klapack.h | 检查 KMLROOT 环境变量与 setvars.sh 是否加载 |
| KML_FFT 编译报 dims 类型错误 | 确认使用 kml_fft_iodim64（guru64）或 kml_fft_iodim（guru）匹配的 plan 接口 |
| SCADSS 链接失败 | 需 mpicc 编译且加 -lkscasolver -lkservice -lklapack_full -lkblas -lkm |
| LAPACKE_* 未定义 | KML 不内置 LAPACKE，需按 [special-cases.md](special-cases.md) 编译 Netlib LAPACKE 或改用 Fortran 接口（加下划线） |
| DftiCopyDescriptor/GetValue 无替代 | 删除相关逻辑或自行实现描述符复制/查询 |
| MUMPs 适配层结果异常 | 检查矩阵数据填充是否已移到初始化（dmumps_c）之前（[adapters.md](adapters.md) 注意事项） |
| x86 侧编译报错 | 检查 __aarch64__ 宏隔离，x86 分支应保留原 MKL 链接 |
| VML 函数未定义 | 确认函数名已全部小写化（vsSin→vssin） |
