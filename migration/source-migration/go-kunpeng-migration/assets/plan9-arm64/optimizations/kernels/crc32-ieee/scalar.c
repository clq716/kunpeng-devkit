#include <stdint.h>

uint32_t UpdateCRC32IEEEScalar(uint32_t crc, const uint8_t *p, int64_t n) {
    uint32_t c = ~crc;
    for (int64_t i = 0; i < n; i++) {
        c ^= (uint32_t)p[i];
        for (int b = 0; b < 8; b++) {
            uint32_t mask = (uint32_t)(-(int32_t)(c & 1u));
            c = (c >> 1) ^ (0xEDB88320u & mask);
        }
    }
    return ~c;
}
