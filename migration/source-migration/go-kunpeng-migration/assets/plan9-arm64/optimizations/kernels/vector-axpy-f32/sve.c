#include <stdint.h>
#include <arm_sve.h>

void kp_axpy_f32_sve(float *dst, int64_t dlen, const float *x, int64_t xlen, const float *y, int64_t ylen, float alpha) {
    int64_t n = dlen < xlen ? dlen : xlen;
    if (ylen < n) n = ylen;
    svfloat32_t va = svdup_f32(alpha);
    int64_t i = 0;
    svbool_t pg = svwhilelt_b32_s64(i, n);
    while (svptest_any(svptrue_b32(), pg)) {
        svfloat32_t vx = svld1_f32(pg, x + i);
        svfloat32_t vy = svld1_f32(pg, y + i);
        svst1_f32(pg, dst + i, svmla_f32_x(pg, vy, vx, va));
        i += (int64_t)svcntw();
        pg = svwhilelt_b32_s64(i, n);
    }
}
