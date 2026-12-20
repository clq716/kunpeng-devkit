#include "vector-fp-add-pair/vector-fp-add-pair.h"

void kp_ordered_pair_add_f32_256(const float *x, int64_t n, const float *y, int64_t ny,
        float *dst, int64_t nd)
{
    (void)ny;
    (void)nd;
    float scratch[112];
    uint16_t groups[] = {128, 8};
    int64_t prefix = 0;
    kp_add_pair_f32(dst, x, y, n, prefix, groups, 2, scratch);
}
