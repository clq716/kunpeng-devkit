#include <arm_neon.h>

double kp_scaled_norm_f64(double x, double y) {
#pragma clang fp contract(off)
    union bits { double f; uint64_t u; };
    const uint64_t inf = 0x7ff0000000000000ULL;
    const union bits a = {.f = __builtin_fabs(x)}, b = {.f = __builtin_fabs(y)};
    // An infinity wins even if the other input is a signaling NaN.
    if (__builtin_expect(a.u >= inf || b.u >= inf, 0)) {
        union bits result = {.u = a.u == inf || b.u == inf ? inf : 0x7ff8000000000001ULL};
        return result.f;
    }
    if (!(a.u | b.u)) return 0.0;
    double hi = a.f > b.f ? a.f : b.f;
    double lo = a.f > b.f ? b.f : a.f;
    double ratio = lo / hi;
    // Preserve the rounding of the square before adding one.
    double sum = 1.0 + ratio * ratio;
    return hi * vget_lane_f64(vsqrt_f64(vdup_n_f64(sum)), 0);
}
