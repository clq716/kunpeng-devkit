#include <stdint.h>

static inline int is_ascii_ws(uint8_t c) {
    return c == 0x20u || c == 0x09u || c == 0x0Au || c == 0x0Du;
}

int64_t kp_skip_whitespace_scalar(const uint8_t *p, int64_t n) {
    int64_t i = 0;
    while (i < n && is_ascii_ws(p[i])) {
        i++;
    }
    return i;
}
