#include "fp-axpy-f32.h"

void kp_ordered_axpy_strided_to_f32(float *dst, int64_t nd, uintptr_t dd, uintptr_t id,
        float alpha, const float *x, int64_t nx, const float *y, int64_t ny,
        uintptr_t n, uintptr_t dx, uintptr_t dy, uintptr_t ix, uintptr_t iy)
{
    (void)nd;
    (void)nx;
    (void)ny;
    kp_axpy_strided_f32(dst, dd, id, alpha, x, y, n, dx, dy, ix, iy);
}
