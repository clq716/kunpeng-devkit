# 编译器隐含语义与静默契约核对

以下 6 类问题编译期通常不报错，但不同编译器默认契约不同会导致运行期静默算错，必须整类系统核对。

## 1. 直接访问文件 `RECL` 单位与无格式 I/O

- `ifort`/`ifx` 对 `UNFORMATTED` 直接访问文件默认以 4 字节字计数（显式加 `-assume byterecl` 才按字节），`gfortran` 固定按 1 字节计数。
- 正例（Good）：统一用 `INQUIRE(IOLENGTH=rec_len) item_list` 计算记录长度。
- 反例（Bad）：沿用 `ifort` 下的字长常量 `OPEN(10, ACCESS='DIRECT', RECL=64)` 直接在 `gfortran` 运行。

## 2. 数组拷贝、指针别名与重分配语义

- 派生类型含 `POINTER` 组件时默认赋值做指针浅拷贝（别名共享），含 `ALLOCATABLE` 组件做深拷贝；优先将值语义数组组件由 `POINTER` 改为 `ALLOCATABLE`。
- 旧版 `ifort` 默认关闭左侧 `ALLOCATABLE` 自动重分配，`gfortran` 默认开启 `-frealloc-lhs`，需核对左侧定长或目标别名假设。
- 非连续切片（如 `A(1:N:2)`）传给显式形状/假定大小子程序或异步通信时，用 `-Warray-temporaries` 审计隐式临时副本。

## 3. 变量默认初始化与栈堆分配

- 老 `ifort` 代码常隐式依赖局部变量零初始化或静态存储，而 `gfortran` 默认在栈上分配未初始化脏值；编译默认加 `-Wuninitialized`，并在阶段 5 用 `-finit-local-zero` 与 `-finit-real=snan` 对拍实锤未初始化依赖。
- 依赖 `/heap-arrays` 的大自动数组在 `gfortran` 易栈溢出，优先改 `ALLOCATABLE`，或配 `-fmax-stack-var-size` 与 `ulimit -s`/`OMP_STACKSIZE`。

## 4. 逻辑位表示与浮点契约

- `.TRUE.` 内存存储值在 `ifort` 常为 `-1`，在 `gfortran` 为 `1`，禁止用 `TRANSFER`/`IAND`/`IOR` 对 `LOGICAL` 做位解释，改用 `MERGE(1, 0, flag)`。
- 严格数值验收必须显式传 `-ffp-contract=off` 并禁止未登记的 `-ffast-math`、`-finit-local-zero`、`-fno-automatic` 或 `-std=legacy`。
