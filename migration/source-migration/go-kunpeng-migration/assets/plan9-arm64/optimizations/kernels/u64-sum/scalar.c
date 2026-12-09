#include <stdint.h>
uint64_t u64_sum_scalar(const uint64_t *a, int64_t n) {
    uint64_t acc = 0;
    for (int64_t i = 0; i < n; i++) acc += a[i];
    return acc;
}
