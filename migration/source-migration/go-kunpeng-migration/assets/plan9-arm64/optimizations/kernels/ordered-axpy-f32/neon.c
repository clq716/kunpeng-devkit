#include "fp-axpy-f32.h"

void kp_ordered_axpy_f32(float alpha, const float *x, int64_t nx, float *y, int64_t ny)
{
    int64_t n = nx < ny ? nx : ny;
    kp_axpy_order_f32(y, alpha, x, y, n);
}
