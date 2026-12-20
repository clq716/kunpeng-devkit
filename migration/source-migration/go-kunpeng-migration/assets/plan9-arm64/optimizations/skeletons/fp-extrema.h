#ifndef KP_FP_EXTREMA_H
#define KP_FP_EXTREMA_H

#include <arm_neon.h>

// IEEE maximum/minimum retain the required sign on zero. If either operand
// is NaN, only the preferred infinity overrides the canonical source result.
static inline double kp_extreme_f64(double x, double y, int maximum) {
    if (__builtin_expect(!__builtin_isunordered(x, y), 1)) {
#if __has_builtin(__builtin_elementwise_maximum) && __has_builtin(__builtin_elementwise_minimum)
        return maximum ? __builtin_elementwise_maximum(x, y) : __builtin_elementwise_minimum(x, y);
#else
        float64x2_t a = vdupq_n_f64(x), b = vdupq_n_f64(y);
        return (maximum ? vmaxq_f64(a, b) : vminq_f64(a, b))[0];
#endif
    }
    union binary64 { double value; uint64_t bits; } a = {.value = x}, b = {.value = y}, r;
    uint64_t chosen = maximum ? 0x7ff0000000000000ULL : 0xfff0000000000000ULL;
    r.bits = a.bits == chosen || b.bits == chosen ? chosen : 0x7ff8000000000001ULL;
    return r.value;
}

#endif
