/* Shared exceptional path for scalar broadcasts with grouped loads.
 * Each nonzero group size is repeated while it fits. The tail is scalar.
 * IEEE binary32/binary64, RN, gradual underflow, masked exceptions, no DN.
 * SPDX-License-Identifier: MulanPSL-2.0
 */
#ifndef KUNPENG_FP_MAP_ORDER_H
#define KUNPENG_FP_MAP_ORDER_H

#include <stdint.h>

static inline int kp_snapshot_backward(const void *dst, const void *src, uintptr_t bytes) {
    uintptr_t gap = (uintptr_t)dst - (uintptr_t)src;
    return gap != 0 && gap < bytes;
}

typedef union { float value; uint32_t bits; } kp_float32;

static inline void kp_grouped_f32(float *dst, const float *src, int64_t n, float c,
        const uint16_t *groups, unsigned count, int constant_first, int tail_constant_first, int multiply) {
    int reverse = kp_snapshot_backward(dst, src, (uintptr_t)n * sizeof(*src));
    kp_float32 k = {.value = c};
    int nan_k = (k.bits << 1) > (0x7f800000u << 1);
    int64_t pos = 0;
#pragma clang loop vectorize(disable) interleave(disable) unroll(disable)
    for (unsigned g = 0; g <= count; ++g) {
        int64_t size = g < count ? groups[g] : 1;
        if (!size) continue;
        int prefer_k = g < count ? constant_first : tail_constant_first;
#pragma clang loop vectorize(disable) interleave(disable) unroll(disable)
        while (n - pos >= size) {
            /* Preserve the original snapshot inside this group, never across groups. */
#pragma clang loop vectorize(disable) interleave(disable) unroll(disable)
            for (int64_t j = 0; j < size; ++j) {
                int64_t i = pos + (reverse ? size - 1 - j : j);
                kp_float32 x = {.value = src[i]}, y;
                int nan_x = (x.bits << 1) > (0x7f800000u << 1);
                if (nan_x || nan_k) {
                    y.bits = (nan_k && (prefer_k || !nan_x) ? k.bits : x.bits) | 0x00400000u;
                } else {
                    y.value = multiply ? x.value * c : x.value + c;
                    if ((y.bits << 1) > (0x7f800000u << 1)) y.bits = 0xffc00000u;
                }
                dst[i] = y.value;
            }
            pos += size;
        }
    }
}

typedef union { double value; uint64_t bits; } kp_float64;

static inline void kp_grouped_f64(double *dst, const double *src, int64_t n, double c,
        const uint16_t *groups, unsigned count, int constant_first, int tail_constant_first, int multiply) {
    int reverse = kp_snapshot_backward(dst, src, (uintptr_t)n * sizeof(*src));
    kp_float64 k = {.value = c};
    int nan_k = (k.bits << 1) > (0x7ff0000000000000ull << 1);
    int64_t pos = 0;
#pragma clang loop vectorize(disable) interleave(disable) unroll(disable)
    for (unsigned g = 0; g <= count; ++g) {
        int64_t size = g < count ? groups[g] : 1;
        if (!size) continue;
        int prefer_k = g < count ? constant_first : tail_constant_first;
#pragma clang loop vectorize(disable) interleave(disable) unroll(disable)
        while (n - pos >= size) {
            /* Preserve the original snapshot inside this group, never across groups. */
#pragma clang loop vectorize(disable) interleave(disable) unroll(disable)
            for (int64_t j = 0; j < size; ++j) {
                int64_t i = pos + (reverse ? size - 1 - j : j);
                kp_float64 x = {.value = src[i]}, y;
                int nan_x = (x.bits << 1) > (0x7ff0000000000000ull << 1);
                if (nan_x || nan_k) {
                    y.bits = (nan_k && (prefer_k || !nan_x) ? k.bits : x.bits) | 0x0008000000000000ull;
                } else {
                    y.value = multiply ? x.value * c : x.value + c;
                    if ((y.bits << 1) > (0x7ff0000000000000ull << 1)) y.bits = 0xfff8000000000000ull;
                }
                dst[i] = y.value;
            }
            pos += size;
        }
    }
}

#endif
