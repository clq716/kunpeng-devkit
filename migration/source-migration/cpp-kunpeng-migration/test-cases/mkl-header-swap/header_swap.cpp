// 用例：MKL 头文件替换 + mkl.h 聚合头拆分（规则：references/kml/headers-types.md + mkl-migration.md）
// 验证点：
//   1. mkl.h 聚合头应拆分为按需头文件（kblas.h 等），并用宏隔离保证 x86 侧可用
//   2. MKL_Complex16 类型在双分支下的承载（KML 侧对应 kml_complex 等）
//   3. 拆分后无残留 mkl.h 引用（4.3.1 残留检查应通过）

#include <stdio.h>
#include "mkl.h"        // 验证点 1：聚合头，应拆分（BLAS 用例 → kblas.h）

int main(void) {
    MKL_Complex16 za, zb, zc;   // 验证点 2：MKL 特有类型
    za.real = 1.0; za.imag = 2.0;
    zb.real = 3.0; zb.imag = 4.0;

    // 复数矩阵乘：C := za*A*zb + zc*C（A 为 1x1 单元素）
    MKL_Complex16 A[1] = {{1.0, 0.0}};
    zc.real = 0.0;  zc.imag = 0.0;
    cblas_zgemm(CblasRowMajor, CblasNoTrans, CblasNoTrans,
                1, 1, 1, &za, A, 1, &zb, &zc, A, 1);

    printf("A = %.1f + %.1fi\n", A[0].real, A[0].imag);
    return 0;
}
