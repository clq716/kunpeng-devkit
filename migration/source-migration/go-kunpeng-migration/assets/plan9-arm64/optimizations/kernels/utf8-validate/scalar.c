#include <stdint.h>

static inline uint8_t kp_utf8_validate_scalar_range(const uint8_t *p, int64_t n) {
    int64_t i = 0;
    while (i < n) {
        while (i + 8 <= n) {
            uint64_t w;
            __builtin_memcpy(&w, p + i, 8);
            if (w & 0x8080808080808080ULL) break;
            i += 8;
        }
        if (i >= n) break;
        uint8_t c = p[i];
        if (c < 0x80u) {
            i++;
            continue;
        }
        if (c < 0xC2u) {
            return 0;
        }
        if (c <= 0xDFu) {
            if (i + 2 > n) return 0;
            if ((p[i + 1] & 0xC0u) != 0x80u) return 0;
            i += 2;
        } else if (c <= 0xEFu) {
            if (i + 3 > n) return 0;
            uint8_t c1 = p[i + 1];
            uint8_t c2 = p[i + 2];
            if ((c1 & 0xC0u) != 0x80u || (c2 & 0xC0u) != 0x80u) return 0;
            if (c == 0xE0u && c1 < 0xA0u) return 0;
            if (c == 0xEDu && c1 >= 0xA0u) return 0;
            i += 3;
        } else if (c <= 0xF4u) {
            if (i + 4 > n) return 0;
            uint8_t c1 = p[i + 1];
            uint8_t c2 = p[i + 2];
            uint8_t c3 = p[i + 3];
            if ((c1 & 0xC0u) != 0x80u || (c2 & 0xC0u) != 0x80u || (c3 & 0xC0u) != 0x80u) return 0;
            if (c == 0xF0u && c1 < 0x90u) return 0;
            if (c == 0xF4u && c1 >= 0x90u) return 0;
            i += 4;
        } else {
            return 0;
        }
    }
    return 1;
}

uint8_t kp_utf8_validate_scalar(const uint8_t *p, int64_t n) {
    return kp_utf8_validate_scalar_range(p, n);
}
