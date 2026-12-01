// 用例：MKL RCI GMRES 迭代求解器（规则：references/kml/structural-rewrite/iss-rci.md）
// 验证点：
//   1. RCI（反向通信接口）循环（dcsrc/dcsrmm + dfgmres 回调）→ KML 一步式
//      KmlSolverFixedPoint/SolverInit...Solve...Free 结构（结构改写，非逐函数替换）
//   2. dfgmres 参数数组 ipar/dpar 语义在 KML 侧由专用结构体/参数承载
//   3. 残差控制/最大迭代数等参数应保留在迁移后接口中
//   4. 语法与 dfgmres_check/dfgmres_get 各控制函数无逐一对应，须按手册整体改写

#include <stdio.h>
#include "mkl_rci.h"         // MKL RCI 头
#include "mkl_spblas.h"

#define N 4
#define SIZE 128

int main(void) {
    double a[] = {4.0, 1.0, 1.0, 3.0};          // 对角阵
    MKL_INT ia[] = {1, 2, 3, 4, 5};
    MKL_INT ja[] = {1, 2, 3, 4};
    double b[N] = {1.0, 1.0, 1.0, 1.0};
    double x[N] = {0.0};
    double rhs[N], tmp[SIZE], dpar[SIZE];
    MKL_INT ipar[128];
    MKL_INT RCI_request;

    ipar[14] = N;                 // 验证点 3：最大迭代
    ipar[15] = 1;                 // 输出残差历史
    dpar[0] = 1e-10;              // 验证点 3：残差阈值

    // 验证点 1/4：整个 RCI 循环应整体改写，不是逐行翻译
    RCI_request = 0;
    while (1) {
        dfgmres(&N, x, b, &RCI_request, ipar, dpar, tmp);
        if (RCI_request == 0) break;
        if (RCI_request == 1) {
            dcsrc(&trans, &N, a, ja, ia, &N, tmp, &N, rhs);
        }
        if (RCI_request == 2) { /* 预条件子占位 */ }
        if (RCI_request == 3) { /* 停机检查 */ }
    }

    printf("x = [%.4f %.4f %.4f %.4f]\n", x[0], x[1], x[2], x[3]);
    return 0;
}

int trans = 0;   // 非转置标志（RCI 回调使用）
