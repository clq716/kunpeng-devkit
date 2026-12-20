/* SPDX-License-Identifier: MulanPSL-2.0 */
#include <arm_neon.h>
#include <stdint.h>

/* Apply the backwards tail before the forward groups. Widen accesses
 * only when the stores cannot change later reads in that batch. */
void kp_ordered_xor_bytes(uint8_t *dst, const uint8_t *a, const uint8_t *b, int64_t n) {
    if (n <= 0) return;
    if (n & 7) {
        // A backwards byte store can change a later input in this tail
        // only for distances one through six below that input.
        if ((uintptr_t)a - (uintptr_t)dst - 1 < 6 || (uintptr_t)b - (uintptr_t)dst - 1 < 6) {
            do {
                --n;
                dst[n] = a[n] ^ b[n];
            } while (n & 7);
        } else {
            if (n & 4) {
                uint32_t x, y;
                n -= 4;
                __builtin_memcpy(&x, a + n, sizeof(x));
                __builtin_memcpy(&y, b + n, sizeof(y));
                x ^= y;
                __builtin_memcpy(dst + n, &x, sizeof(x));
            }
            if (n & 2) {
                uint16_t x, y;
                n -= 2;
                __builtin_memcpy(&x, a + n, sizeof(x));
                __builtin_memcpy(&y, b + n, sizeof(y));
                x ^= y;
                __builtin_memcpy(dst + n, &x, sizeof(x));
            }
            if (n & 1) {
                --n;
                dst[n] = a[n] ^ b[n];
            }
        }
    }
    if (n & 8) {
        n -= 8;
        vst1_u8(dst + n, veor_u8(vld1_u8(a + n), vld1_u8(b + n)));
    }
    // Earlier groups can change a later read in the same unrolled batch
    // only when dst starts 1..63 bytes after either input.
    uintptr_t da = (uintptr_t)dst - (uintptr_t)a;
    uintptr_t db = (uintptr_t)dst - (uintptr_t)b;
    int64_t i = 0;
    if (da - 1 >= 63 && db - 1 >= 63) {
        for (; n - i >= 64; i += 64) {
            uint8x16_t r0 = veorq_u8(vld1q_u8(a + i), vld1q_u8(b + i));
            uint8x16_t r1 = veorq_u8(vld1q_u8(a + i + 16), vld1q_u8(b + i + 16));
            uint8x16_t r2 = veorq_u8(vld1q_u8(a + i + 32), vld1q_u8(b + i + 32));
            uint8x16_t r3 = veorq_u8(vld1q_u8(a + i + 48), vld1q_u8(b + i + 48));
            vst1q_u8(dst + i, r0);
            vst1q_u8(dst + i + 16, r1);
            vst1q_u8(dst + i + 32, r2);
            vst1q_u8(dst + i + 48, r3);
        }
    }
    for (; i < n; i += 16)
        vst1q_u8(dst + i, veorq_u8(vld1q_u8(a + i), vld1q_u8(b + i)));
}
