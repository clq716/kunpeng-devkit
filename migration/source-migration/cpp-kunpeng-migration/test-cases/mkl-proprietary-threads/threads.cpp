// 用例：mkl_set_num_threads 全局线程接口按库拆分（规则：references/kml/build-linking.md B.2.1「线程数设置」）
// 验证点：
//   1. mkl_set_num_threads(4) KML 无全局对应，应拆分为 BlasSetNumThreads(4)（kblas.h）
//   2. 头文件 #include "mkl.h" 随之切换/拆分
//   3. mkl_get_max_threads 无对应，应宏隔离或改造（KML 需逐库查询）
//   4. BLAS_NUM_THREADS / OMP_NUM_THREADS 环境变量可作为等价运行时手段（文档记录项）

#include <stdio.h>
#include "mkl.h"

int main(void) {
    mkl_set_num_threads(4);          // 验证点 1：按库拆分
    int t = mkl_get_max_threads();  // 验证点 3：无对应
    printf("max threads = %d\n", t);
    return 0;
}
