/* Strided binary32 dot products with separate multiply and add rounding.
 * Default IEEE environment, gradual underflow. Do not use fast math.
 * SPDX-License-Identifier: MulanPSL-2.0
 */
#include "fp-dot-f32.h"

/* Four contiguous terms folded into the {even, odd} lane pair, each lane in
 * element order. Replay restores operand order per operation. */
static inline __attribute__((always_inline)) float32x2_t
kp_dot32_pair(float32x2_t acc, const float *x, const float *y, int replay) {
#pragma clang fp contract(off)
    if (!replay) {
        acc = vadd_f32(acc, vmul_f32(vld1_f32(x), vld1_f32(y)));
        return vadd_f32(acc, vmul_f32(vld1_f32(x + 2), vld1_f32(y + 2)));
    }
    acc = (float32x2_t){kp_dot32_step(acc[0], x[0], y[0], 1), kp_dot32_step(acc[1], x[1], y[1], 1)};
    return (float32x2_t){kp_dot32_step(acc[0], x[2], y[2], 1), kp_dot32_step(acc[1], x[3], y[3], 1)};
}

/* floor(n/4) leading terms split into the even and odd lanes, each lane in
 * element order; lanes merge only when n >= 4, then the remaining terms are
 * added in order. Only dereference actual indices. Unsigned addition preserves
 * decreasing and zero steps. Callers prove start and end bounds before selection. */
static inline __attribute__((always_inline)) float
kp_dot32_stride(const float *x, const float *y, uintptr_t n, uintptr_t dx, uintptr_t dy,
        uintptr_t ix, uintptr_t iy, int replay) {
    /* acc[0] is the even lane, acc[1] the odd lane; both start at +0. */
    float32x2_t acc = vdup_n_f32(0);
    uintptr_t m = n & ~(uintptr_t)3;
    if (dx == 1 && dy == 1) {
        for (uintptr_t c = 0; m - c >= 4; c += 4) {
            acc = kp_dot32_pair(acc, x + ix, y + iy, replay);
            ix += 4; iy += 4;
        }
    } else {
        for (uintptr_t c = 0; m - c >= 2; c += 2) {
            acc[0] = kp_dot32_step(acc[0], x[ix], y[iy], replay);
            ix += dx; iy += dy;
            acc[1] = kp_dot32_step(acc[1], x[ix], y[iy], replay);
            ix += dx; iy += dy;
        }
    }
    float r = acc[0];
    if (m) r = kp_dot32_add(acc[0], acc[1], replay);
    for (uintptr_t t = m; t < n; ++t) {
        r = kp_dot32_step(r, x[ix], y[iy], replay);
        ix += dx; iy += dy;
    }
    return r;
}

float kp_ordered_dot_strided_f32(const float *x, int64_t nx, const float *y, int64_t ny, uintptr_t n,
        uintptr_t dx, uintptr_t dy, uintptr_t ix, uintptr_t iy)
{
    (void)nx;
    (void)ny;
    float r = kp_dot32_stride(x, y, n, dx, dy, ix, iy, 0);
    if (__builtin_expect(__builtin_isnan(r), 0))
        return kp_dot32_stride(x, y, n, dx, dy, ix, iy, 1);
    return r;
}
