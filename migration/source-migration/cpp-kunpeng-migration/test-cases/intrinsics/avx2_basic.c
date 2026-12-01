// 用例：AVX2/AVX-512 intrinsics 迁移（规则：references/intrinsics-migration.md 案例 2/5/6）
// 验证点：
//   1. _mm256_loadu_si256/_mm256_add_epi32（8 路 int32）→ NEON 两条 128 位（uint32x4_t ×2）
//   2. AVX-512 _mm512_add_pd（8 路 double）→ 4 条 float64x2_t（2 路每条）
//   3. _mm_movemask_ps → vshrq_n_u32 提符号位 + vshlq_u32 逐 lane 位权 {1,2,4,8} +
//      vaddvq_u32 水平求和（AArch64 专属 intrinsic）
//   4. AVX_STRATEGY=neon 时不引入 ksl 库，纯 NEON 直译；avx2ki 策略则保留原代码走 -lavx2ki

#include <stdio.h>
#include <immintrin.h>   // x86 intrinsics 聚合头，应替换为 arm_neon.h（验证点 1）

int main(void) {
    // ---- 验证点 1：AVX2 8 路 int32 加 ----
    __m256i va = _mm256_loadu_si256((__m256i*)(int32_t[8]){1,2,3,4,5,6,7,8});
    __m256i vb = _mm256_set1_epi32(1);
    __m256i vc = _mm256_add_epi32(va, vb);
    int32_t out[8];
    _mm256_storeu_si256((__m256i*)out, vc);
    printf("add = ");
    for (int i = 0; i < 8; i++) printf("%d ", out[i]);
    printf("\n");

    // ---- 验证点 2：AVX-512 8 路 double 加 ----
    __m512d da = _mm512_set1_pd(0.5);
    __m512d db = _mm512_set1_pd(1.5);
    __m512d dc = _mm512_add_pd(da, db);
    double dout[8] __attribute__((aligned(64)));
    _mm512_store_pd(dout, dc);
    printf("fpd = %.1f %.1f %.1f %.1f\n", dout[0], dout[1], dout[2], dout[3]);

    // ---- 验证点 3：movemask 提取 4 个符号位 ----
    __m128 s = _mm_setr_ps(1.0f, -2.0f, 3.0f, -4.0f);
    int mask = _mm_movemask_ps(s);
    printf("mask = %d (expect 0b1010 = 10)\n", mask);
    return 0;
}
