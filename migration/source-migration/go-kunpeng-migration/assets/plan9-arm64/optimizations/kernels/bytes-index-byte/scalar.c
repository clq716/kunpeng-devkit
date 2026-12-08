#include <stdint.h>

int64_t IndexByteScalar(const uint8_t *p, int64_t n, uint8_t needle) {
    for (int64_t i = 0; i < n; i++) {
        if (p[i] == needle) return i;
    }
    return -1;
}
