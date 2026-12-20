#include <arm_neon.h>

float kp_sqrt_f32(float x) {
    union { float value; uint32_t bits; } u = {.value = x};
    const uint32_t magnitude = u.bits & 0x7fffffffu;
    if (magnitude > 0x7f800000u) {
        u.bits |= 0x400000u;
        return u.value;
    }
    if ((u.bits & 0x80000000u) && magnitude != 0) {
        u.bits = 0xffc00000u;
        return u.value;
    }
    return vget_lane_f32(vsqrt_f32(vdup_n_f32(x)), 0);
}
