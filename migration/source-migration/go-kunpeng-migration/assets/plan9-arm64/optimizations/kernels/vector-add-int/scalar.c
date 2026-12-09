#include <stdint.h>

/* Element-wise integer wraparound add over byte-backed buffers:
 * n = min(dlen, alen, blen) / (elem_bits/8) lanes, elem_bits in {16, 32}.
 * dst[i] = a[i] + b[i] per lane with two's-complement wraparound, so the
 * operation is signedness-agnostic at a fixed width (int16 and uint32 share
 * the same bitwise result). dst, a and b must keep the element alignment of
 * the declared lane width (2-byte for 16, 4-byte for 32) at offset 0, which
 * Go typed slices guarantee. n = 0 or an unsupported elem_bits writes
 * nothing. Only plain wraparound add lives here: saturating add, modular
 * (Barrett/Montgomery) reduction and carry-propagating add are separate
 * operators. */
void kp_vadd_int_scalar(uint8_t *dst, int64_t dlen, const uint8_t *a, int64_t alen,
                        const uint8_t *b, int64_t blen, int64_t elem_bits) {
    if (elem_bits == 16) {
        int64_t nd = dlen / 2, na = alen / 2, nb = blen / 2;
        int64_t n = nd < na ? nd : na;
        if (nb < n) {
            n = nb;
        }
        int16_t *d = (int16_t *)(void *)dst;
        const int16_t *x = (const int16_t *)(const void *)a;
        const int16_t *y = (const int16_t *)(const void *)b;
        for (int64_t i = 0; i < n; i++) {
            d[i] = (int16_t)((uint16_t)x[i] + (uint16_t)y[i]);
        }
    } else if (elem_bits == 32) {
        int64_t nd = dlen / 4, na = alen / 4, nb = blen / 4;
        int64_t n = nd < na ? nd : na;
        if (nb < n) {
            n = nb;
        }
        uint32_t *d = (uint32_t *)(void *)dst;
        const uint32_t *x = (const uint32_t *)(const void *)a;
        const uint32_t *y = (const uint32_t *)(const void *)b;
        for (int64_t i = 0; i < n; i++) {
            d[i] = x[i] + y[i];
        }
    }
}
