// 用例：x86 专有头文件迁移（规则：references/x86-header-migration.md）
// 验证点：
//   1. immintrin.h → arm_neon.h（aarch64 分支），x86 分支保留
//   2. cpuid.h 的 __get_cpuid 硬件探测 → getauxval(AT_HWCAP) + HWCAP_AES/HWCAP_SHA2
//      （AES/SHA 指令运行时存在性检查，缺失时执行会 SIGILL）
//   3. intrin.h（MSVC）无直接替代，逐函数改写（如 __cpuid → getauxval）

#include <stdio.h>
#if defined(__x86_64__) || defined(_M_X64)
#include <immintrin.h>
#include <cpuid.h>
#endif

int main(void) {
    unsigned int eax, ebx, ecx, edx;
    int has_aes = 0, has_sha = 0;

#if defined(__x86_64__) || defined(_M_X64)
    // 验证点 2：x86 侧保留
    if (__get_cpuid(1, &eax, &ebx, &ecx, &edx)) {
        has_aes = (ecx & bit_AES) != 0;
    }
    unsigned int e7a, e7b, e7c, e7d;
    if (__get_cpuid_count(7, 0, &e7a, &e7b, &e7c, &e7d)) {
        has_sha = (e7b & bit_SHA) != 0;
    }
#elif defined(__aarch64__)
    // 验证点 2/3：aarch64 侧新分支（getauxval, HWCAP_AES = 1<<3, HWCAP_SHA2 = 1<<6）
    // #include <sys/auxv.h>
    // unsigned long hwcaps = getauxval(AT_HWCAP);
    // has_aes = (hwcaps & HWCAP_AES) != 0;
    // has_sha = (hwcaps & HWCAP_SHA2) != 0;
    (void)eax; (void)ebx; (void)ecx; (void)edx;
#endif

    printf("AES=%d SHA=%d\n", has_aes, has_sha);
    return 0;
}
