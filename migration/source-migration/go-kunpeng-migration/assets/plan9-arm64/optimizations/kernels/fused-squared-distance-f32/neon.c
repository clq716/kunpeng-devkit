#include "fp-fused-order.h"

float kp_fused_squared_distance_f32(const float *x, int64_t n, const float *y, int64_t m)
{
    (void)m;
    return kp_fused_order(x, n, y, 1);
}
