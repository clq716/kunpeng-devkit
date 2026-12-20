/* SPDX-License-Identifier: MulanPSL-2.0 */
#include <arm_neon.h>
#include <stdint.h>

void kp_select_12_words(uint64_t *dst, int64_t nd, const uint64_t *a, int64_t na,
                        const uint64_t *b, int64_t nb, int64_t cond) {
    (void)nd;
    (void)na;
    (void)nb;
    /* Compare the low dword before broadcast. A set bit selects the second input. */
    uint64x2_t mask = vdupq_n_u64(0 - (uint64_t)((uint32_t)cond == 0));
    uint64x2_t x[6], y[6];
    /* The output can overlap either input at any offset. */
    for (int i = 0; i < 6; i++) x[i] = vld1q_u64(a + 2*i);
    for (int i = 0; i < 6; i++) y[i] = vld1q_u64(b + 2*i);
    for (int i = 0; i < 6; i++) vst1q_u64(dst + 2*i, vbslq_u64(mask, y[i], x[i]));
}
