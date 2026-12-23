#include <arm_neon.h>
#include <stdint.h>

/* NEON tier of the span coverage accumulator, baseline armv8-a+simd only.
 *
 * Processes 4 int32 deltas per iteration. The intra-group prefix sum is
 * built with two shift-and-add steps (vextq against a zero vector),
 * mirrored by a running offset broadcast from the last lane of the
 * previous group. Each lane then goes through the same wrap-then-scale
 * contract as the scalar tier: wrapping add, abs, logical >> shift,
 * unsigned min against 255, exact 4-byte store. A scalar tail keeps the
 * running offset alive across group boundaries.
 *
 * No runtime ISA probe is required: NEON is baseline on aarch64. */

void RasterCoverageAccumNEON(uint8_t *dst, int64_t dlen, const int32_t *src, int64_t slen, int64_t w, int64_t shift) {
    if (w <= 0) return;
    if (dlen < w || slen < w) return;
    const int32x4_t vzero = vdupq_n_s32(0);
    const uint32x4_t v255 = vdupq_n_u32(255u);
    const int32x4_t vright = vdupq_n_s32(-(int32_t)(shift & 31)); /* a negative left shift is a right shift */
    int32x4_t voffset = vzero;
    int64_t i = 0;
    for (; i + 4 <= w; i += 4) {
        int32x4_t x = vld1q_s32(src + i);
        /* prefix step 1: x += [0, s0, s1, s2] */
        int32x4_t sh1 = vextq_s32(vzero, x, 3);
        x = vaddq_s32(x, sh1);
        /* prefix step 2: x += [0, 0, p0, p1] => inclusive prefix sum */
        int32x4_t sh2 = vextq_s32(vzero, x, 2);
        x = vaddq_s32(x, sh2);
        /* add running total carried from previous groups */
        x = vaddq_s32(x, voffset);
        uint32x4_t a = vreinterpretq_u32_s32(vabsq_s32(x));
        uint32x4_t y = vshlq_u32(a, vright);
        y = vminq_u32(y, v255);
        /* narrow lanes and store exactly 4 bytes */
        uint16x4_t t16 = vmovn_u32(y);
        uint8x8_t t8 = vmovn_u16(vcombine_u16(t16, t16));
        uint32_t packed = vget_lane_u32(vreinterpret_u32_u8(t8), 0);
        __builtin_memcpy(dst + i, &packed, sizeof(packed));
        /* broadcast last lane as the next running total */
        voffset = vdupq_laneq_s32(x, 3);
    }
    uint32_t acc = (uint32_t)vgetq_lane_s32(voffset, 0);
    for (; i < w; i++) {
        acc += (uint32_t)src[i]; /* wrapping 32-bit add */
        int32_t c = (int32_t)acc;
        uint32_t a = (c < 0) ? (0u - (uint32_t)c) : (uint32_t)c;
        uint32_t y = a >> (shift & 31);
        if (y > 255u) y = 255u;
        dst[i] = (uint8_t)y;
    }
}
