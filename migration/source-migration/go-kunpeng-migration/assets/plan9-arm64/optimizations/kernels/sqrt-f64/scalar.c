#include <arm_neon.h>

double kp_sqrt_f64(double x) {
    union { double value; uint64_t bits; } u = {.value = x};
    const uint64_t magnitude = u.bits & 0x7fffffffffffffffu;
    if (magnitude > 0x7ff0000000000000u) {
        u.bits |= 0x8000000000000u;
        return u.value;
    }
    if ((u.bits & 0x8000000000000000u) && magnitude != 0) {
        u.bits = 0xfff8000000000000u;
        return u.value;
    }
    return vget_lane_f64(vsqrt_f64(vdup_n_f64(x)), 0);
}
