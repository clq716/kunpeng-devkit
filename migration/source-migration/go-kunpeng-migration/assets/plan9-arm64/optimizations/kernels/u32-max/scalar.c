#include <stdint.h>
#include "numeric_ops.h"

uint32_t MaxU32Scalar(const uint32_t *a, int64_t alen) {
    return kp_max_u32_scalar(a, alen);
}
