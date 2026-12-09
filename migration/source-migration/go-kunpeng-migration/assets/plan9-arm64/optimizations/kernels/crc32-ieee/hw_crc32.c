#include <stdint.h>
#include "hash_ops.h"

uint32_t UpdateCRC32IEEEHW(uint32_t crc, const uint8_t *p, int64_t n) {
    return kp_crc32_ieee_update_hw(crc, p, n);
}
