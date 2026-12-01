// 用例：MKL DFTI 实数 R2C 批量变换（规则：references/kml/structural-rewrite/fft.md 案例 2）
// 验证点：
//   1. DFTI_REAL + DftiComputeForward = R2C 方向（与 C2R 区分：Backward 才是 C2R）
//   2. 批量 many（DFTI_NUMBER_OF_TRANSFORMS=2）+ 距离设置 → kml_fft_plan_many_dft_r2c
//   3. R2C 输出为 n/2+1 个复数（共轭对称半谱），缓冲区大小不得按 n 个复数分配
//   4. DFTI_INPUT/DISTANCE 参数落点为 howmany_dims 结构，不再有键值设置

#include <stdio.h>
#include "mkl_dfti.h"

#define N 6
#define BATCH 2

int main(void) {
    double sig[BATCH][N];
    double out_re[BATCH][N / 2 + 1], out_im[BATCH][N / 2 + 1];
    for (int b = 0; b < BATCH; b++)
        for (int i = 0; i < N; i++) sig[b][i] = b * 10 + i;

    DFTI_DESCRIPTOR_HANDLE hand = NULL;
    DftiCreateDescriptor(&hand, DFTI_DOUBLE, DFTI_REAL, 1, N);
    DftiSetValue(hand, DFTI_NUMBER_OF_TRANSFORMS, BATCH);     // 验证点 2
    DftiSetValue(hand, DFTI_INPUT_DISTANCE,  N);              // 验证点 4
    DftiSetValue(hand, DFTI_OUTPUT_DISTANCE, N / 2 + 1);      // 验证点 3：半谱距离
    DftiCommitDescriptor(hand);

    DftiComputeForward(hand, sig, out_re, out_im);   // 验证点 1：Forward = R2C

    printf("batch0 X[0] = %.2f + %.2fi\n", out_re[0][0], out_im[0][0]);
    printf("batch1 X[3] = %.2f + %.2fi\n", out_re[1][3], out_im[1][3]);

    DftiFreeDescriptor(&hand);
    return 0;
}
