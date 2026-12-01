// 用例：MKL VML 短名函数直换（规则：references/kml/vml.md）
// 验证点：
//   1. vsAdd/vdMul/vsSin 等短名函数 KML VML 同签名直换（-lkvml）
//   2. vm?Mul（混合精度）等其他命名模式按 vml.md 映射处理
//   3. VML 精度模式（VML_HA/VML_EP）无 KML 对应时应宏隔离降级

#include <stdio.h>
#include "mkl_vml_functions.h"   // 应替换为 KML VML 头（kvml.h，以 $KML_INCLUDE 实际为准）

#define N 4

int main(void) {
    float  a[N] = {0.0f, 1.5708f, 3.14159f, 4.71239f};
    float  b[N] = {1.0f, 2.0f, 3.0f, 4.0f};
    float  y1[N], y2[N];
    double da[N] = {1.0, 2.0, 3.0, 4.0};
    double db[N] = {0.5, 0.5, 0.5, 0.5};
    double y3[N];

    vsAdd(N, a, b, y1);          // 验证点 1：短名直换
    vsSin(N, a, y2);            // 验证点 1：短名直换
    vdMul(N, da, db, y3);        // 验证点 1：短名直换

    printf("y1 = %.2f %.2f %.2f %.2f\n", y1[0], y1[1], y1[2], y1[3]);
    printf("y2 = %.4f %.4f %.4f %.4f\n", y2[0], y2[1], y2[2], y2[3]);
    printf("y3 = %.2f %.2f %.2f %.2f\n", y3[0], y3[1], y3[2], y3[3]);
    return 0;
}
