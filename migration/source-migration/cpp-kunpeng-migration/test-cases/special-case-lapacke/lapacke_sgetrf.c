// 用例：LAPACKE C 接口 → Fortran 接口调用方式改造（规则：references/kml/special-cases.md LAPACKE 特例）
// 验证点：
//   1. KML 不内置 LAPACKE，LAPACKE_sgetrf → sgetrf_（Fortran 接口，C 调用加下划线）
//   2. 所有标量参数变为指针传递（&m, &n, &lda），info 为输出 int
//   3. 列主序语义保持（LAPACKE_ROW_MAJOR 若原为行主序，需先转置矩阵或改用列主序数据）
//   4. 或替换为自编 Netlib LAPACKE（特殊场景），默认走 Fortran 接口路径

#include <stdio.h>
#include "mkl_lapacke.h"   // MKL LAPACKE C 接口头

#define M 3

int main(void) {
    double a[M * M] = {                    // 3x3 行主序
        2.0, 1.0, 1.0,
        4.0, 3.0, 3.0,
        8.0, 7.0, 9.0
    };
    int ipiv[M];
    int info;

    // 验证点 1/2/3：LAPACKE_sgetrf → sgetrf_(&m, &n, a, &lda, ipiv, &info)
    // 注意行列主序：MKL LAPACKE 提供 ROW_MAJOR，Fortran 接口只有列主序
    info = LAPACKE_sgetrf(LAPACKE_ROW_MAJOR, M, M, a, M, ipiv);

    printf("LU info = %d\n", info);
    printf("U[0][0] = %.2f\n", a[0]);
    return 0;
}
