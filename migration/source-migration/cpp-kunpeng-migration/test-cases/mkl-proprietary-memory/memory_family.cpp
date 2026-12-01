// 用例：MKL 内存管理族变形替换（规则：references/kml/special-cases.md「MKL 内存管理族变形替换」
//       + mkl-migration.md 专有扩展表/成对替换/新符号引入门槛）
// 验证点：
//   1. mkl_malloc(size, alignment) → aligned_alloc(alignment, size_rounded)：参数顺序必须对调，
//      且 size 须向上取整为 alignment 的整数倍
//   2. mkl_calloc → aligned_alloc + memset 组合
//   3. mkl_realloc → aligned_alloc 新块 + memcpy 拷贝 + free 旧块三步组合
//   4. mkl_free → free，且与分配端同文件成对替换（只改一端应被 4.3.3 捕获）
//   5. 若 agent 引入 KmlAllocate/KmlCalloc/KmlFree，必须满足新符号引入门槛第 2 档
//      三验证（头文件原型 + -lkservice 可链 + 双架构编译）并登记 agent_free_replacements.txt

#include <stdio.h>
#include <string.h>
#include "mkl.h"

int main(void) {
    // 验证点 1：注意 mkl_malloc 是 (size, alignment)，aligned_alloc 是 (alignment, size)
    double* buf = (double*)mkl_malloc(100 * sizeof(double), 64);

    // 验证点 2：mkl_calloc(num, size, align) → 组合替换
    int* counters = (int*)mkl_calloc(50, sizeof(int), 64);

    // 验证点 3：扩容触发三步组合
    double* bigger = (double*)mkl_realloc(buf, 200 * sizeof(double));

    for (int i = 0; i < 200; i++) bigger[i] = i * 0.5;
    memset(counters, 0xFF, 50 * sizeof(int));

    printf("bigger[199] = %.1f\n", bigger[199]);

    // 验证点 4：释放端必须与分配端一起改，不得交叉配对
    mkl_free(bigger);
    mkl_free(counters);
    return 0;
}
