/* vector-ramp-i32 NEON tier.
 * Same semantics as the scalar tier: dst[i] = base + i with 32-bit wrap.
 * 8 int32 (32 bytes) per iteration: index table {0..7}, base broadcast,
 * one vaddq; the carried vector steps by 8 like the source asm stepping Y0
 * by the [8..] constant. Tail of 1..7 elements is scalar. */
#include <stdint.h>
#include <arm_neon.h>

void kp_ramp_i32_neon(int32_t *dst, int64_t n, int32_t base)
{
    static const int32_t idx8[8] = { 0, 1, 2, 3, 4, 5, 6, 7 };
    const int32x4_t lo = vld1q_s32(idx8);
    const int32x4_t hi = vld1q_s32(idx8 + 4);
    const int32x4_t basev = vdupq_n_s32(base);
    const int32x4_t step8 = vdupq_n_s32(8);
    int32x4_t v0 = vaddq_s32(basev, lo);
    int32x4_t v1 = vaddq_s32(basev, hi);
    int64_t i = 0;
    for (; i + 8 <= n; i += 8) {
        vst1q_s32(dst + i, v0);
        vst1q_s32(dst + i + 4, v1);
        v0 = vaddq_s32(v0, step8);
        v1 = vaddq_s32(v1, step8);
    }
    uint32_t b = (uint32_t)base;
    for (; i < n; i++) {
        dst[i] = (int32_t)(b + (uint32_t)i);
    }
}
