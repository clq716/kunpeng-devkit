#include <stdint.h>
uint8_t utf8_ascii_valid_scalar(const uint8_t *p, int64_t n) {
    int64_t i = 0;
    uint64_t mask = 0x8080808080808080ULL;
    for (; i + 8 <= n; i += 8) {
        uint64_t w;
        __builtin_memcpy(&w, p + i, 8);
        if (w & mask) return 0;
    }
    for (; i < n; i++) {
        if (p[i] & 0x80) return 0;
    }
    return 1;
}
