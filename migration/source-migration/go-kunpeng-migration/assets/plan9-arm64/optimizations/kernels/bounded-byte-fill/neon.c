/* Bounded stores only. Every overlap observes the same replicated byte.
 * SPDX-License-Identifier: MulanPSL-2.0
 */
#include <arm_neon.h>
#include <stdint.h>

__attribute__((no_builtin("memset")))
void kp_bounded_byte_fill(uint8_t *dst, int64_t n, uint8_t value)
{
    if (n >= 16) {
        uint8x16_t v = vdupq_n_u8(value);
        int64_t i = 0;
        for (; n - i >= 64; i += 64) {
            vst1q_u8(dst + i, v);
            vst1q_u8(dst + i + 16, v);
            vst1q_u8(dst + i + 32, v);
            vst1q_u8(dst + i + 48, v);
        }
        if (i == n) return;
        for (; n - i >= 16; i += 16)
            vst1q_u8(dst + i, v);
        if (i < n) vst1q_u8(dst + (n - 16), v);
        return;
    }
    if (n >= 8) {
        uint8x8_t v = vdup_n_u8(value);
        vst1_u8(dst, v);
        vst1_u8(dst + (n - 8), v);
        return;
    }
    while (n > 0)
        dst[--n] = value;
}
