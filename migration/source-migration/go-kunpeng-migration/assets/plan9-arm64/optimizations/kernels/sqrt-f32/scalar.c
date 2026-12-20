#include <arm_neon.h>

float kp_sqrt_f32(float x) {
    // In default FP mode FSQRT preserves the NaN payload and quiets it.
    // The source result always carries the input sign, including invalid
    // negative roots, which must produce a negative indefinite NaN.
    float root = vget_lane_f32(vsqrt_f32(vdup_n_f32(x)), 0);
    return __builtin_copysignf(root, x);
}
