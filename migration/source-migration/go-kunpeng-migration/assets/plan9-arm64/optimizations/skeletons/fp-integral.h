#ifndef KP_FP_INTEGRAL_H
#define KP_FP_INTEGRAL_H

// FRINT preserves signed zero, infinities and all finite integral values.
// Select the original input for NaNs to preserve the signaling bit and payload.
static inline int kp_preserve_integral(double x) {
    return __builtin_isnan(x);
}

#endif
