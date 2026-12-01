// 用例：MKL BLAS/LAPACK API 兼容直换（规则：references/mkl-migration.md「核心结论」）
// 验证点：
//   1. cblas_dgemm/cblas_sgemv/LAPACKE_sgetrf 等标准接口签名不变，函数调用代码零改动
//   2. 头文件切换为 kblas.h（MKL_STRATEGY=kml 时）
//   3. 链接库切换 -lmkl_rt → -lkblas（含 LAPACK 时 -lklapack_full -lkblas -lkservice）
//   4. MKL_INT 类型仍在使用（应被识别并保留/替换为 KML 等价类型）

#include <stdio.h>
#include "mkl_cblas.h"   // 验证点 2：应替换为 kblas.h

int main(void) {
    double A[6] = {1.0, 2.0, 3.0, 4.0, 5.0, 6.0};   // 2x3
    double B[6] = {7.0, 8.0, 9.0, 10.0, 11.0, 12.0}; // 3x2
    double C[4] = {0.0};

    // 验证点 1：C := A*B，行列主序参数与 MKL 完全一致，零改动
    cblas_dgemm(CblasRowMajor, CblasNoTrans, CblasNoTrans,
                2, 2, 3, 1.0, A, 3, B, 2, 0.0, C, 2);

    printf("C = [%.1f %.1f; %.1f %.1f]\n", C[0], C[1], C[2], C[3]);

    double x[3] = {1.0, 1.0, 1.0};
    double y[2] = {0.0};
    cblas_dgemv(CblasRowMajor, CblasNoTrans, 2, 3, 1.0, A, 3, x, 1, 0.0, y, 1);
    printf("y = [%.1f %.1f]\n", y[0], y[1]);
    return 0;
}
