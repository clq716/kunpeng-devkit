#include "fp-axpy-f32.h"

void kp_ordered_axpy_strided_f32(float alpha, const float *x, float *y,
        uintptr_t n, uintptr_t dx, uintptr_t dy, uintptr_t ix, uintptr_t iy)
{
    kp_axpy_strided_f32(y, dy, iy, alpha, x, y, n, dx, dy, ix, iy);
}
