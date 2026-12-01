// 用例：MKL DFTI 实数 C2R 逆变换（规则：references/kml/structural-rewrite/fft.md 案例 3）
// 验证点：
//   1. DFTI_REAL + DftiComputeBackward = C2R 方向（与 R2C 的 Forward 区分）
//   2. 收敛为 kml_fft_plan_dft_c2r_1d
//   3. 输入为 n/2+1 个复数（共轭对称半谱），输出为 n 个实数——缓冲区大小是最易错点
//   4. DFTI_BACKWARD_SCALE 无 KML 参数对应（1/n 常用于归一化），须 execute 后自行乘

#include <stdio.h>
#include "mkl_dfti.h"

#define N 8

int main(void) {
    double spec_re[N / 2 + 1] = {36.0, -4.0, -4.0, -4.0, -4.0};   // 验证点 3：n/2+1 个
    double spec_im[N / 2 + 1] = {0.0};
    double real_out[N];

    DFTI_DESCRIPTOR_HANDLE hand = NULL;
    DftiCreateDescriptor(&hand, DFTI_DOUBLE, DFTI_REAL, 1, N);
    DftiSetValue(hand, DFTI_BACKWARD_SCALE, 1.0 / N);   // 验证点 4：无参数对应
    DftiCommitDescriptor(hand);

    DftiComputeBackward(hand, spec_re, spec_im, real_out);   // 验证点 1：Backward = C2R

    for (int i = 0; i < N; i++)
        printf("x[%d] = %.2f\n", i, real_out[i]);

    DftiFreeDescriptor(&hand);
    return 0;
}
