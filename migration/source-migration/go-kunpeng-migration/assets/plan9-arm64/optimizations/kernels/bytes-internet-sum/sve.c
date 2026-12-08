#include <stdint.h>
#include "crypto_storage_ops.h"

uint16_t InternetSumSVE(const uint8_t *p, int64_t n) {
    return kp_internet_sum_sve(p, n);
}
