#ifndef KP_FP_EXTREMA_H
#define KP_FP_EXTREMA_H

#include <stdint.h>

// Handle the preferred infinity before either NaN, then distinguish the signs of zero.
static inline double kp_extreme_f64(double x, double y, int maximum) {
    union binary64 { double value; uint64_t bits; } a = {.value = x}, b = {.value = y}, r;
    const uint64_t inf = 0x7ff0000000000000ULL;
    const uint64_t chosen = maximum ? inf : 0xfff0000000000000ULL;
    if (a.bits == chosen || b.bits == chosen) {
        r.bits = chosen;
    } else if ((a.bits << 1) > (inf << 1) || (b.bits << 1) > (inf << 1)) {
        r.bits = 0x7ff8000000000001ULL;
    } else if (((a.bits | b.bits) << 1) == 0) {
        r.bits = maximum ? a.bits & b.bits : a.bits | b.bits;
    } else {
        return (maximum ? x > y : x < y) ? x : y;
    }
    return r.value;
}

#endif
