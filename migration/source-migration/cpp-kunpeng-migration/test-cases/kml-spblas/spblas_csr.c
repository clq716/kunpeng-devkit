// 用例：MKL SPBLAS CSR 稀疏矩阵乘（规则：references/kml/spblas.md）
// 验证点：
//   1. mkl_dcsrmm（0 基 CSR）→ kml_dcsrmm，注意 SPBLAS 参数顺序与 MKL 不同，
//      以 $KML_INCLUDE 头文件原型为准（此前已修复的参数顺序陷阱）
//   2. 稀疏句柄类型转换：MKL 用裸指针描述 CSR，KML 用 kml_sparse_matrix_t 句柄，
//      需 KmlSparseMatrixCreateCSR + KmlSparseMatrixSetCSR 一套流程
//   3. 线程设置 kml_set_thread_num（kspblas.h）在稀疏计算前调用

#include <stdio.h>
#include "mkl_spblas.h"

#define ROWS 3
#define COLS 3

int main(void) {
    // CSR: A = [1 0 2; 0 3 0; 4 0 5]
    MKL_INT nrows = ROWS, ncols = COLS;
    double a[]  = {1.0, 2.0, 3.0, 4.0, 5.0};
    MKL_INT ia[] = {1, 3, 4, 6};      // 1 基行指针
    MKL_INT ja[] = {1, 3, 2, 1, 3};    // 列索引

    char transa = 'N';
    double alpha = 1.0, beta = 0.0;
    char matdescra[6] = {'G', 'L', 'N', 'U', 'F', 'C'};   // general, lower, no-diag, ...
    double b[COLS] = {1.0, 1.0, 1.0};
    double c[ROWS] = {0.0};

    // 验证点 1/2：注意参数顺序与句柄构造流程
    mkl_dcsrmm(&transa, &nrows, &ncols, &nrows,
               &alpha, matdescra, a, ja, ia, ia + 1,
               b, &ncols, &beta, c, &nrows);

    printf("c = [%.1f %.1f %.1f]\n", c[0], c[1], c[2]);
    return 0;
}
