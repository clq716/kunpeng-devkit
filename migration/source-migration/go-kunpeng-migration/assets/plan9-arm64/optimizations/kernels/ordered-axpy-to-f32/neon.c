#include "fp-axpy-f32.h"

void kp_ordered_axpy_to_f32(float *dst, int64_t nd, float alpha, const float *x, int64_t nx,
        const float *y, int64_t ny)
{
    int64_t n = nx < ny ? nx : ny;
    if (nd < n) n = nd;
    kp_axpy_order_f32(dst, alpha, x, y, n);
}
