#include "vector-fp-sub-pair/vector-fp-sub-pair.h"

void kp_ordered_pair_sub_f32_aligned_128(const float *x, int64_t n, const float *y, int64_t ny,
        float *dst, int64_t nd)
{
    (void)ny;
    (void)nd;
    float scratch[48];
    uint16_t groups[] = {64, 4};
    int64_t prefix = ((uintptr_t)0 - (uintptr_t)y) % 16 / sizeof(*y);
    kp_sub_pair_f32(dst, x, y, n, prefix, groups, 2, scratch);
}
