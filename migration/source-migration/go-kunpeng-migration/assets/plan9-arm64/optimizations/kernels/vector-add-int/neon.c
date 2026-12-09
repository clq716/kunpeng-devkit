#include <stdint.h>
#include <arm_neon.h>

/* NEON tier: plain wraparound lane add, 16 lanes of int16 or 4 lanes of
 * uint32 per q register (baseline NEON VADD, no feature macros). Alignment
 * and aliasing contract identical to the scalar tier; n = 0 or unsupported
 * elem_bits writes nothing. */
void kp_vadd_int_neon(uint8_t *dst, int64_t dlen, const uint8_t *a, int64_t alen,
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
        int64_t i = 0;
        for (; i + 16 <= n; i += 16) {
            vst1q_s16(d + i,     vaddq_s16(vld1q_s16(x + i),     vld1q_s16(y + i)));
            vst1q_s16(d + i + 8, vaddq_s16(vld1q_s16(x + i + 8), vld1q_s16(y + i + 8)));
        }
        for (; i + 8 <= n; i += 8) {
            vst1q_s16(d + i, vaddq_s16(vld1q_s16(x + i), vld1q_s16(y + i)));
        }
        for (; i < n; i++) {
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
        int64_t i = 0;
        for (; i + 12 <= n; i += 12) {
            vst1q_u32(d + i,      vaddq_u32(vld1q_u32(x + i),      vld1q_u32(y + i)));
            vst1q_u32(d + i + 4,  vaddq_u32(vld1q_u32(x + i + 4),  vld1q_u32(y + i + 4)));
            vst1q_u32(d + i + 8,  vaddq_u32(vld1q_u32(x + i + 8),  vld1q_u32(y + i + 8)));
        }
        for (; i + 4 <= n; i += 4) {
            vst1q_u32(d + i, vaddq_u32(vld1q_u32(x + i), vld1q_u32(y + i)));
        }
        for (; i < n; i++) {
            d[i] = x[i] + y[i];
        }
    }
}
