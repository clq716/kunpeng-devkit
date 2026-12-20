/* Separate multiply and add with SSE NaN precedence and ordered stores.
 * SPDX-License-Identifier: MulanPSL-2.0
 */
#ifndef KUNPENG_FP_AXPY_F32_H
#define KUNPENG_FP_AXPY_F32_H

#include <stdint.h>
#include "fp-pair.h"

static inline __attribute__((always_inline)) float kp_axpy_lane_f32(float x, float factor, float y) {
#pragma clang fp contract(off)
    float product = kp_pair_lane_f32(x, factor, KP_PAIR_MUL);
    return kp_pair_lane_f32(product, y, KP_PAIR_ADD);
}

static inline __attribute__((always_inline)) float32x4_t kp_axpy_pair_f32(const float *x, float factor,
        const float *y) {
#pragma clang fp contract(off)
    float32x4_t product = vmulq_n_f32(vld1q_f32(x), factor);
    return vaddq_f32(product, vld1q_f32(y));
}

/* On a NaN, recompute the group in source operand order before any store.
 * A NaN product always survives the subsequent addition. */
static inline __attribute__((always_inline)) void kp_axpy_group_f32(
        float *dst, float factor, const float *x, const float *y, int width) {
    float32x4_t a = kp_axpy_pair_f32(x, factor, y);
    if (width == 16) {
        float32x4_t b = kp_axpy_pair_f32(x + 4, factor, y + 4);
        float32x4_t c = kp_axpy_pair_f32(x + 8, factor, y + 8);
        float32x4_t d = kp_axpy_pair_f32(x + 12, factor, y + 12);
        float high = vmaxvq_f32(vmaxq_f32(vmaxq_f32(a, b), vmaxq_f32(c, d)));
        if (high == high) {
            vst1q_f32(dst, a);
            vst1q_f32(dst + 4, b);
            vst1q_f32(dst + 8, c);
            vst1q_f32(dst + 12, d);
            return;
        }
    } else {
        float high = vmaxvq_f32(a);
        if (high == high) {
            vst1q_f32(dst, a);
            return;
        }
    }
    float values[16];
    for (int i = 0; i < width; ++i) values[i] = kp_axpy_lane_f32(x[i], factor, y[i]);
    for (int i = 0; i < width; ++i) dst[i] = values[i];
}

/* Peel up to three items for the 16-byte alignment of y, then groups of
 * sixteen, groups of four, and single items. Each group reads its sources
 * before any store in that group; groups advance in forward order. */
static inline __attribute__((always_inline)) void kp_axpy_order_f32(
        float *dst, float factor, const float *x, const float *y, int64_t n) {
    int64_t i = 0;
    for (; i < 3 && i < n && ((uintptr_t)(y + i) & 15); ++i)
        dst[i] = kp_axpy_lane_f32(x[i], factor, y[i]);
    for (; n - i >= 16; i += 16) kp_axpy_group_f32(dst + i, factor, x + i, y + i, 16);
    for (; n - i >= 4; i += 4) kp_axpy_group_f32(dst + i, factor, x + i, y + i, 4);
    for (; i < n; ++i) dst[i] = kp_axpy_lane_f32(x[i], factor, y[i]);
}

/* Check first and last indices in mathematical integers at the call site.
 * Unsigned addition of a negative step then recovers the valid lower index.
 * Counts above INT64_MAX cannot name a valid length, so nothing is written.
 * Groups are read before any store, including when a step is zero. */
static inline __attribute__((always_inline)) void kp_axpy_strided_f32(
        float *dst, uintptr_t dd, uintptr_t id, float factor,
        const float *x, const float *y, uintptr_t n,
        uintptr_t dx, uintptr_t dy, uintptr_t ix, uintptr_t iy) {
#pragma clang fp contract(off)
    if (n == 0 || n > (uintptr_t)INT64_MAX) return;
    if (dx == 1 && dy == 1 && dd == 1) {
        for (; n >= 4; n -= 4, ix += 4, iy += 4, id += 4)
            kp_axpy_group_f32(dst + id, factor, x + ix, y + iy, 4);
        for (; n > 0; --n, ++ix, ++iy, ++id)
            dst[id] = kp_axpy_lane_f32(x[ix], factor, y[iy]);
        return;
    }
    for (; n >= 4; n -= 4) {
        float a = x[ix] * factor + y[iy];
        float b = x[ix + dx] * factor + y[iy + dy];
        float c = x[ix + 2 * dx] * factor + y[iy + 2 * dy];
        float d = x[ix + 3 * dx] * factor + y[iy + 3 * dy];
        if (__builtin_expect(a != a || b != b || c != c || d != d, 0)) {
            a = kp_axpy_lane_f32(x[ix], factor, y[iy]);
            b = kp_axpy_lane_f32(x[ix + dx], factor, y[iy + dy]);
            c = kp_axpy_lane_f32(x[ix + 2 * dx], factor, y[iy + 2 * dy]);
            d = kp_axpy_lane_f32(x[ix + 3 * dx], factor, y[iy + 3 * dy]);
        }
        dst[id] = a;
        dst[id + dd] = b;
        dst[id + 2 * dd] = c;
        dst[id + 3 * dd] = d;
        ix += 4 * dx;
        iy += 4 * dy;
        id += 4 * dd;
    }
    /* The tail is strictly one item per read and store; never pair it. */
    for (; n > 0; --n) {
        dst[id] = kp_axpy_lane_f32(x[ix], factor, y[iy]);
        ix += dx;
        iy += dy;
        id += dd;
    }
}

#endif
