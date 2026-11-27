#include <stdint.h>
void bytes_xor_scalar(uint8_t *dst, int64_t dlen, const uint8_t *a, int64_t alen, const uint8_t *b, int64_t blen) {
    int64_t n = dlen < alen ? dlen : alen;
    if (blen < n) n = blen;
    int64_t i = 0;
    for (; i + 8 <= n; i += 8) {
        uint64_t va, vb;
        __builtin_memcpy(&va, a + i, 8);
        __builtin_memcpy(&vb, b + i, 8);
        uint64_t vr = va ^ vb;
        __builtin_memcpy(dst + i, &vr, 8);
    }
    for (; i < n; i++) dst[i] = a[i] ^ b[i];
}
