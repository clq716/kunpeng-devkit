#include <arm_neon.h>
#include <stdint.h>
uint64_t u64_sum_neon(const uint64_t *a, int64_t n) {
    uint64x2_t acc0 = vdupq_n_u64(0), acc1 = vdupq_n_u64(0);
    int64_t i = 0;
    for (; i + 4 <= n; i += 4) {
        acc0 = vaddq_u64(acc0, vld1q_u64(a + i));
        acc1 = vaddq_u64(acc1, vld1q_u64(a + i + 2));
    }
    acc0 = vaddq_u64(acc0, acc1);
    uint64_t sum = vgetq_lane_u64(acc0, 0) + vgetq_lane_u64(acc0, 1);
    for (; i < n; i++) sum += a[i];
    return sum;
}
