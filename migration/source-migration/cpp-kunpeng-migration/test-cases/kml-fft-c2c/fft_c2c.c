// 用例：MKL DFTI 一维 C2C 基础变换（规则：references/kml/structural-rewrite/fft.md 案例 2）
// 验证点：
//   1. 三步描述符模型（DftiCreateDescriptor → DftiSetValue → DftiCommitDescriptor）
//      收敛为一步 kml_fft_plan_dft_c2c_1d
//   2. 方向=COMPLEX、存储=交织、形态=1d 单变换 → 唯一接口 kml_fft_plan_dft_c2c_1d
//   3. DftiComputeForward → kml_fft_execute_dft；DftiFreeDescriptor → kml_fft_destroy_plan
//   4. DFTI_FORWARD_SCALE 无 KML 参数对应，须 execute 后自行乘或注释说明

#include <stdio.h>
#include "mkl_dfti.h"

#define N 8

int main(void) {
    double re[N], im[N];
    for (int i = 0; i < N; i++) { re[i] = i + 1.0; im[i] = 0.0; }

    DFTI_DESCRIPTOR_HANDLE hand = NULL;
    // 验证点 1/2：三步 → 一步 plan
    DftiCreateDescriptor(&hand, DFTI_DOUBLE, DFTI_COMPLEX, 1, N);
    DftiSetValue(hand, DFTI_PLACEMENT, DFTI_INPLACE);
    DftiCommitDescriptor(hand);

    DftiComputeForward(hand, re, im);   // 验证点 3

    printf("X[0] = %.2f + %.2fi\n", re[0], im[0]);
    printf("X[1] = %.2f + %.2fi\n", re[1], im[1]);

    DftiFreeDescriptor(&hand);          // 验证点 3
    return 0;
}
