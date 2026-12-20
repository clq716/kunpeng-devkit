/* Binary32 dot lane steps with separate multiply and add rounding.
 * Default IEEE environment, gradual underflow. Do not use fast math.
 * SPDX-License-Identifier: MulanPSL-2.0
 */
#ifndef KUNPENG_FP_DOT_F32_H
#define KUNPENG_FP_DOT_F32_H

#include "fp-pair.h"

static inline __attribute__((always_inline)) float
kp_dot32_add(float a, float b, int replay) {
    return replay ? kp_pair_lane_f32(a, b, KP_PAIR_ADD) : a + b;
}

static inline __attribute__((always_inline)) float
kp_dot32_step(float sum, float x, float y, int replay) {
#pragma clang fp contract(off)
    if (!replay) return sum + x * y;
    return kp_dot32_add(sum, kp_pair_lane_f32(x, y, KP_PAIR_MUL), 1);
}

#endif
