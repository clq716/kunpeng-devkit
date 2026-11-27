#include "hash_ops.h"
uint32_t crc32c_hw(uint32_t crc, const uint8_t *p, int64_t n) {
    return kp_crc32c_update_hw(crc, p, n);
}
