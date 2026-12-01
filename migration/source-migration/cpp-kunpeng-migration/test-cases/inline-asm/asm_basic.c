// 用例：x86 内联汇编迁移（规则：references/inline-asm-migration.md 模式 1/2/5）
// 验证点：
//   1. rdtsc（模式 2）→ aarch64 mrs cntvct_el0，宏隔离保留 x86 分支
//   2. CPUID（模式 1）→ getauxval(AT_HWCAP)，无原型/无手册支撑的方案不得引入
//   3. x87 栈式浮点（模式 5）无单指令对应，必须整体改写为纯 C 表达式
//      （fld/fmul/fstp → return a*b），依赖 80 位中间精度的代码需标注精度差异
//   4. 全部替换遵循宏隔离框架（x86 保留 + aarch64 新增 + 可选 fallback）

#include <stdio.h>
#include <stdint.h>
#if defined(__x86_64__) || defined(_M_X64)
#include <cpuid.h>
#endif

inline double x87_mul(double a, double b) {
    double r;
#if defined(__x86_64__)
    __asm__ volatile(
        "fldl  %1\n\t"
        "fmull %2\n\t"
        "fstpl %0\n\t"
        : "=m"(r)
        : "m"(a), "m"(b));
    return r;
#elif defined(__aarch64__)
    return a * b;    // 验证点 3：整段改写为纯 C
#else
    return a * b;
#endif
}

int main(void) {
    uint64_t t;
#if defined(__x86_64__) || defined(_M_X64)
    uint32_t lo, hi;
    __asm__ volatile("rdtsc" : "=a"(lo), "=d"(hi));   // 验证点 1
    t = ((uint64_t)hi << 32) | lo;
#elif defined(__aarch64__)
    __asm__ volatile("mrs %0, cntvct_el0" : "=r"(t)); // 验证点 1：ARM 侧新分支
#else
    t = 0;
#endif

    double p = x87_mul(3.0, 4.0);
    printf("tsc = %llu, x87_mul = %.1f\n", (unsigned long long)t, p);
    return 0;
}
