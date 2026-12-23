#include <stdint.h>
#include "crypto_storage_ops.h"

uint16_t InternetSumScalar(const uint8_t *p, int64_t n, uint16_t initial, uint16_t xorout) {
    return kp_internet_sum_finish(kp_internet_sum_scalar(p, n), initial, xorout);
}
