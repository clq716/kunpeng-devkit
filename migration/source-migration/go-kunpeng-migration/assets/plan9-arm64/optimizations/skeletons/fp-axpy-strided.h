/* Explicit starting indices and signed steps encoded as uintptr.
 * SPDX-License-Identifier: MulanPSL-2.0
 */
#ifndef KUNPENG_FP_AXPY_STRIDED_H
#define KUNPENG_FP_AXPY_STRIDED_H

#include "fp-axpy-order.h"

/* Check first and last indices in mathematical integers at the call site.
 * Unsigned addition of a negative step then recovers the valid lower index.
 * Groups are read before any store, including when a step is zero. */
static inline __attribute__((always_inline)) void kp_axpy_strided(
        double *dst, uintptr_t dd, uintptr_t id, double factor,
        const double *x, const double *y, uintptr_t n,
        uintptr_t dx, uintptr_t dy, uintptr_t ix, uintptr_t iy) {
#pragma clang fp contract(off)
    if (n == 0) return;
    if (dx == 1 && dy == 1 && dd == 1) {
        for (; n >= 4; n -= 4, id += 4, ix += 4, iy += 4)
            kp_axpy_group(dst + id, factor, x + ix, y + iy, 4);
        if (n >= 2) {
            kp_axpy_group(dst + id, factor, x + ix, y + iy, 2);
            ix += 2;
            iy += 2;
            id += 2;
        }
        if (n & 1) dst[id] = kp_axpy_lane(x[ix], factor, y[iy]);
        return;
    }
    for (; n >= 4; n -= 4) {
        double a = x[ix] * factor + y[iy];
        double b = x[ix + dx] * factor + y[iy + dy];
        double c = x[ix + 2 * dx] * factor + y[iy + 2 * dy];
        double d = x[ix + 3 * dx] * factor + y[iy + 3 * dy];
        double high = vmaxvq_f64(vmaxq_f64((float64x2_t){a, b}, (float64x2_t){c, d}));
        if (__builtin_expect(high != high, 0)) {
            a = kp_axpy_lane(x[ix], factor, y[iy]);
            b = kp_axpy_lane(x[ix + dx], factor, y[iy + dy]);
            c = kp_axpy_lane(x[ix + 2 * dx], factor, y[iy + 2 * dy]);
            d = kp_axpy_lane(x[ix + 3 * dx], factor, y[iy + 3 * dy]);
        }
        dst[id] = a;
        dst[id + dd] = b;
        dst[id + 2 * dd] = c;
        dst[id + 3 * dd] = d;
        ix += 4 * dx;
        iy += 4 * dy;
        id += 4 * dd;
    }
    if (n >= 2) {
        double a = kp_axpy_lane(x[ix], factor, y[iy]);
        double b = kp_axpy_lane(x[ix + dx], factor, y[iy + dy]);
        dst[id] = a;
        dst[id + dd] = b;
        ix += 2 * dx;
        iy += 2 * dy;
        id += 2 * dd;
    }
    if (n & 1) dst[id] = kp_axpy_lane(x[ix], factor, y[iy]);
}

#endif
