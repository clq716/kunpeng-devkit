#include <arm_neon.h>

double kp_sqrt_f64(double x) {
    // In default FP mode FSQRT preserves the NaN payload and quiets it.
    // The source result always carries the input sign, including invalid
    // negative roots, which must produce a negative indefinite NaN.
    double root = vget_lane_f64(vsqrt_f64(vdup_n_f64(x)), 0);
    return __builtin_copysign(root, x);
}
