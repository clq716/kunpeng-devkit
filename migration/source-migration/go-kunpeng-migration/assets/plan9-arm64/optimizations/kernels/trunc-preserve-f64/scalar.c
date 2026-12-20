#include "fp-integral.h"

double kp_trunc_preserve_f64(double x) {
    return kp_preserve_integral(x) ? x : __builtin_trunc(x);
}
