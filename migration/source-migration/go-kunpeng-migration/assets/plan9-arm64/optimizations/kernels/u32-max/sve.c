#include <stdint.h>
#include "numeric_ops.h"

uint32_t MaxU32SVE(const uint32_t *a, int64_t alen) {
    return kp_max_u32_sve(a, alen);
}
