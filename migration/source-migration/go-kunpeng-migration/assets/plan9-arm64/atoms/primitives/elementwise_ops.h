#ifndef KP_ELEMENTWISE_OPS_H
#define KP_ELEMENTWISE_OPS_H
/* Element-wise operations and reductions whose operator is a parameter.
 *
 * Callers pass the operator as a constant, so inlining removes the selection.
 * Every loop reads a group before writing it: identical or separate buffers
 * are supported, partly overlapping buffers are not. */
#include <stdint.h>
#if defined(__ARM_NEON)
#include <arm_neon.h>
#endif
#if defined(__ARM_FEATURE_SVE)
#include <arm_sve.h>
#endif

enum { KP_LOGIC_AND = 0, KP_LOGIC_OR = 1, KP_LOGIC_XOR = 2, KP_LOGIC_ANDNOT = 3 };
enum { KP_ARITH_ADD = 0, KP_ARITH_SUB = 1, KP_ARITH_MUL = 2, KP_ARITH_DIV = 3 };

/* ---- Bitwise logic ---- */
static inline uint64_t kp_logic_u64(uint64_t a, uint64_t b, int64_t op) {
    return op == KP_LOGIC_OR ? (a | b) : op == KP_LOGIC_XOR ? (a ^ b) : op == KP_LOGIC_ANDNOT ? (a & ~b) : (a & b);
}

static inline void kp_logic_bytes_scalar(uint8_t *dst, const uint8_t *a, const uint8_t *b, int64_t n, int64_t op) {
    int64_t i = 0;
    for (; i + 8 <= n; i += 8) {
        uint64_t x, y;
        __builtin_memcpy(&x, a + i, 8);
        __builtin_memcpy(&y, b + i, 8);
        x = kp_logic_u64(x, y, op);
        __builtin_memcpy(dst + i, &x, 8);
    }
    for (; i < n; i++) dst[i] = (uint8_t)kp_logic_u64(a[i], b[i], op);
}

static inline uint64_t kp_logic_popcount_scalar(const uint8_t *a, const uint8_t *b, int64_t n, int64_t op) {
    uint64_t total = 0;
    int64_t i = 0;
    for (; i + 8 <= n; i += 8) {
        uint64_t x, y;
        __builtin_memcpy(&x, a + i, 8);
        __builtin_memcpy(&y, b + i, 8);
        total += (uint64_t)__builtin_popcountll(kp_logic_u64(x, y, op));
    }
    for (; i < n; i++) total += (uint64_t)__builtin_popcountll(kp_logic_u64(a[i], b[i], op) & 0xffu);
    return total;
}

#if defined(__ARM_NEON)
static inline uint8x16_t kp_logic_u8x16(uint8x16_t a, uint8x16_t b, int64_t op) {
    return op == KP_LOGIC_OR ? vorrq_u8(a, b) : op == KP_LOGIC_XOR ? veorq_u8(a, b) : op == KP_LOGIC_ANDNOT ? vbicq_u8(a, b) : vandq_u8(a, b);
}

static inline void kp_logic_bytes_neon(uint8_t *dst, const uint8_t *a, const uint8_t *b, int64_t n, int64_t op) {
    int64_t i = 0;
    for (; i + 64 <= n; i += 64) {
        uint8x16x4_t x = vld1q_u8_x4(a + i), y = vld1q_u8_x4(b + i);
        x.val[0] = kp_logic_u8x16(x.val[0], y.val[0], op);
        x.val[1] = kp_logic_u8x16(x.val[1], y.val[1], op);
        x.val[2] = kp_logic_u8x16(x.val[2], y.val[2], op);
        x.val[3] = kp_logic_u8x16(x.val[3], y.val[3], op);
        vst1q_u8_x4(dst + i, x);
    }
    for (; i + 16 <= n; i += 16) vst1q_u8(dst + i, kp_logic_u8x16(vld1q_u8(a + i), vld1q_u8(b + i), op));
    kp_logic_bytes_scalar(dst + i, a + i, b + i, n - i, op);
}

static inline uint64_t kp_logic_popcount_neon(const uint8_t *a, const uint8_t *b, int64_t n, int64_t op) {
    uint64_t total = 0;
    int64_t i = 0;
    while (i + 64 <= n) {
        /* 31 rounds of at most 8 per byte stay below 256. */
        uint8x16_t c0 = vdupq_n_u8(0), c1 = c0, c2 = c0, c3 = c0;
        for (int round = 0; round < 31 && i + 64 <= n; round++, i += 64) {
            uint8x16x4_t x = vld1q_u8_x4(a + i), y = vld1q_u8_x4(b + i);
            c0 = vaddq_u8(c0, vcntq_u8(kp_logic_u8x16(x.val[0], y.val[0], op)));
            c1 = vaddq_u8(c1, vcntq_u8(kp_logic_u8x16(x.val[1], y.val[1], op)));
            c2 = vaddq_u8(c2, vcntq_u8(kp_logic_u8x16(x.val[2], y.val[2], op)));
            c3 = vaddq_u8(c3, vcntq_u8(kp_logic_u8x16(x.val[3], y.val[3], op)));
        }
        uint16x8_t low = vaddq_u16(vpaddlq_u8(c0), vpaddlq_u8(c1)), high = vaddq_u16(vpaddlq_u8(c2), vpaddlq_u8(c3));
        total += (uint64_t)vaddlvq_u16(low) + (uint64_t)vaddlvq_u16(high);
    }
    for (; i + 16 <= n; i += 16) total += (uint64_t)vaddlvq_u8(vcntq_u8(kp_logic_u8x16(vld1q_u8(a + i), vld1q_u8(b + i), op)));
    return total + kp_logic_popcount_scalar(a + i, b + i, n - i, op);
}
#endif

#if defined(__ARM_FEATURE_SVE)
static inline svuint8_t kp_logic_svu8(svbool_t pg, svuint8_t a, svuint8_t b, int64_t op) {
    return op == KP_LOGIC_OR ? svorr_u8_x(pg, a, b) : op == KP_LOGIC_XOR ? sveor_u8_x(pg, a, b)
         : op == KP_LOGIC_ANDNOT ? svbic_u8_x(pg, a, b) : svand_u8_x(pg, a, b);
}

static inline void kp_logic_bytes_sve(uint8_t *dst, const uint8_t *a, const uint8_t *b, int64_t n, int64_t op) {
    if (n <= 0) return;
    for (uint64_t i = 0; i < (uint64_t)n; i += svcntb()) {
        svbool_t pg = svwhilelt_b8(i, (uint64_t)n);
        svst1_u8(pg, dst + i, kp_logic_svu8(pg, svld1_u8(pg, a + i), svld1_u8(pg, b + i), op));
    }
}

static inline uint64_t kp_logic_popcount_sve(const uint8_t *a, const uint8_t *b, int64_t n, int64_t op) {
    uint64_t total = 0, i = 0, end = n > 0 ? (uint64_t)n : 0;
    while (i < end) {
        svuint8_t count = svdup_n_u8(0);
        for (int round = 0; round < 31 && i < end; round++, i += svcntb()) {
            svbool_t pg = svwhilelt_b8(i, end);
            count = svadd_u8_m(pg, count, svcnt_u8_z(pg, kp_logic_svu8(pg, svld1_u8(pg, a + i), svld1_u8(pg, b + i), op)));
        }
        total += svaddv_u8(svptrue_b8(), count);
    }
    return total;
}
#endif

/* ---- Largest or smallest element ----
 * identity != 0 starts from the identity of the operation, which is also the result for an empty input;
 * identity == 0 starts from the first element and returns zero for an empty input.
 * The comparison keeps the current value when the new one is a NaN; propagate_nan != 0 returns a NaN instead. */
#define KP_EXTREMA_SCALAR(S, T, LOWEST, HIGHEST, ISNAN)                                                                   \
    static inline T kp_extrema_##S##_scalar(const T *a, int64_t n, int64_t want_max, int64_t identity, int64_t propagate_nan) {\
        if (n <= 0 && !identity) return (T)0;                                                                             \
        T best = identity ? (want_max ? (T)(LOWEST) : (T)(HIGHEST)) : a[0];                                               \
        for (int64_t i = 0; i < n; i++) {                                                                                 \
            T v = a[i];                                                                                                   \
            if (propagate_nan && ISNAN(v)) return v;                                                                      \
            if (want_max ? v > best : v < best) best = v;                                                                 \
        }                                                                                                                 \
        return best;                                                                                                      \
    }
#define KP_NEVER_NAN(v) 0
#define KP_IS_NAN(v) ((v) != (v))
KP_EXTREMA_SCALAR(i32, int32_t, INT32_MIN, INT32_MAX, KP_NEVER_NAN)
KP_EXTREMA_SCALAR(u32, uint32_t, 0, UINT32_MAX, KP_NEVER_NAN)
KP_EXTREMA_SCALAR(i64, int64_t, INT64_MIN, INT64_MAX, KP_NEVER_NAN)
KP_EXTREMA_SCALAR(u64, uint64_t, 0, UINT64_MAX, KP_NEVER_NAN)
KP_EXTREMA_SCALAR(f32, float, -__builtin_inff(), __builtin_inff(), KP_IS_NAN)
KP_EXTREMA_SCALAR(f64, double, -__builtin_inf(), __builtin_inf(), KP_IS_NAN)

#if defined(__ARM_NEON)
/* PICK keeps the better of the running value m and the new value v in every lane. */
#define KP_PICK_MINMAX(X, m, v) (want_max ? vmaxq_##X(m, v) : vminq_##X(m, v))
#define KP_PICK_COMPARE(X, m, v) vbslq_##X(want_max ? vcgtq_##X(v, m) : vcgtq_##X(m, v), v, m)
#define KP_PICK_FLOAT(X, m, v) (propagate_nan ? KP_PICK_MINMAX(X, m, v) : KP_PICK_COMPARE(X, m, v))
#define KP_EXTREMA_NEON(S, X, T, VT, LANES, PICK)                                                                         \
    static inline T kp_extrema_##S##_neon(const T *a, int64_t n, int64_t want_max, int64_t identity, int64_t propagate_nan) {\
        if (n < LANES) return kp_extrema_##S##_scalar(a, n, want_max, identity, propagate_nan);                           \
        int64_t i = LANES;                                                                                                \
        VT m0 = vld1q_##X(a), m1, m2, m3;                                                                                 \
        T lanes[LANES];                                                                                                   \
        if (!identity) m0 = PICK(X, vdupq_n_##X(a[0]), m0);                                                               \
        else m0 = PICK(X, vdupq_n_##X(kp_extrema_##S##_scalar(a, 0, want_max, 1, 0)), m0);                                \
        m1 = m2 = m3 = m0;                                                                                                \
        for (; i + 4 * LANES <= n; i += 4 * LANES) {                                                                      \
            VT v0 = vld1q_##X(a + i), v1 = vld1q_##X(a + i + LANES);                                                      \
            VT v2 = vld1q_##X(a + i + 2 * LANES), v3 = vld1q_##X(a + i + 3 * LANES);                                      \
            m0 = PICK(X, m0, v0);                                                                                         \
            m1 = PICK(X, m1, v1);                                                                                         \
            m2 = PICK(X, m2, v2);                                                                                         \
            m3 = PICK(X, m3, v3);                                                                                         \
        }                                                                                                                 \
        m0 = PICK(X, PICK(X, m0, m1), PICK(X, m2, m3));                                                                   \
        for (; i + LANES <= n; i += LANES) {                                                                              \
            VT v = vld1q_##X(a + i);                                                                                      \
            m0 = PICK(X, m0, v);                                                                                          \
        }                                                                                                                 \
        if (i < n) {                                                                                                      \
            VT v = vld1q_##X(a + n - LANES);                                                                              \
            m0 = PICK(X, m0, v);                                                                                          \
        }                                                                                                                 \
        vst1q_##X(lanes, m0);                                                                                             \
        return kp_extrema_##S##_scalar(lanes, LANES, want_max, 0, propagate_nan);                                         \
    }
KP_EXTREMA_NEON(i32, s32, int32_t, int32x4_t, 4, KP_PICK_MINMAX)
KP_EXTREMA_NEON(u32, u32, uint32_t, uint32x4_t, 4, KP_PICK_MINMAX)
KP_EXTREMA_NEON(i64, s64, int64_t, int64x2_t, 2, KP_PICK_COMPARE)
KP_EXTREMA_NEON(u64, u64, uint64_t, uint64x2_t, 2, KP_PICK_COMPARE)
KP_EXTREMA_NEON(f32, f32, float, float32x4_t, 4, KP_PICK_FLOAT)
KP_EXTREMA_NEON(f64, f64, double, float64x2_t, 2, KP_PICK_FLOAT)
#endif

#if defined(__ARM_FEATURE_SVE)
#define KP_SV_PICK_INT(S, m, v) (want_max ? svmax_##S##_m(pg, m, v) : svmin_##S##_m(pg, m, v))
#define KP_SV_PICK_FLOAT(S, m, v)                                                                                         \
    (propagate_nan ? KP_SV_PICK_INT(S, m, v)                                                                              \
                   : svsel_##S(want_max ? svcmpgt_##S(pg, v, m) : svcmplt_##S(pg, v, m), v, m))
#define KP_EXTREMA_SVE(S, X, T, VT, BITS, COUNT, PICK)                                                                    \
    static inline T kp_extrema_##S##_sve(const T *a, int64_t n, int64_t want_max, int64_t identity, int64_t propagate_nan) {\
        if (n <= 0) return kp_extrema_##S##_scalar(a, n, want_max, identity, propagate_nan);                              \
        VT best = svdup_n_##X(identity ? kp_extrema_##S##_scalar(a, 0, want_max, 1, 0) : a[0]);                           \
        VT other = best;                                                                                                  \
        svbool_t pg = svptrue_b##BITS();                                                                                  \
        uint64_t i = 0, step = COUNT(), end = (uint64_t)n;                                                                \
        for (; i + 2 * step <= end; i += 2 * step) {                                                                      \
            VT v0 = svld1_##X(pg, a + i), v1 = svld1_##X(pg, a + i + step);                                               \
            best = PICK(X, best, v0);                                                                                     \
            other = PICK(X, other, v1);                                                                                   \
        }                                                                                                                 \
        best = PICK(X, best, other);                                                                                      \
        for (; i < end; i += step) {                                                                                      \
            pg = svwhilelt_b##BITS(i, end);                                                                               \
            VT v = svld1_##X(pg, a + i);                                                                                  \
            best = PICK(X, best, v);                                                                                      \
        }                                                                                                                 \
        return want_max ? svmaxv_##X(svptrue_b##BITS(), best) : svminv_##X(svptrue_b##BITS(), best);                      \
    }
KP_EXTREMA_SVE(i32, s32, int32_t, svint32_t, 32, svcntw, KP_SV_PICK_INT)
KP_EXTREMA_SVE(u32, u32, uint32_t, svuint32_t, 32, svcntw, KP_SV_PICK_INT)
KP_EXTREMA_SVE(i64, s64, int64_t, svint64_t, 64, svcntd, KP_SV_PICK_INT)
KP_EXTREMA_SVE(u64, u64, uint64_t, svuint64_t, 64, svcntd, KP_SV_PICK_INT)
KP_EXTREMA_SVE(f32, f32, float, svfloat32_t, 32, svcntw, KP_SV_PICK_FLOAT)
KP_EXTREMA_SVE(f64, f64, double, svfloat64_t, 64, svcntd, KP_SV_PICK_FLOAT)
#endif

/* ---- Floating-point arithmetic, one operation per element and no fused steps ---- */
#define KP_ARITH_ONE(a, b) (op == KP_ARITH_SUB ? (a) - (b) : op == KP_ARITH_MUL ? (a) * (b) : op == KP_ARITH_DIV ? (a) / (b) : (a) + (b))
#define KP_ARITH_SCALAR(S, T)                                                                                             \
    static inline void kp_arith_##S##_scalar(T *dst, const T *a, const T *b, int64_t n, int64_t op) {                     \
        for (int64_t i = 0; i < n; i++) dst[i] = KP_ARITH_ONE(a[i], b[i]);                                                \
    }                                                                                                                     \
    static inline void kp_arith_const_##S##_scalar(T *dst, const T *a, T c, int64_t n, int64_t op) {                      \
        for (int64_t i = 0; i < n; i++) dst[i] = KP_ARITH_ONE(a[i], c);                                                   \
    }
KP_ARITH_SCALAR(f32, float)
KP_ARITH_SCALAR(f64, double)

#if defined(__ARM_NEON)
#define KP_ARITH_VEC(S, a, b)                                                                                             \
    (op == KP_ARITH_SUB ? vsubq_##S(a, b) : op == KP_ARITH_MUL ? vmulq_##S(a, b)                                          \
     : op == KP_ARITH_DIV ? vdivq_##S(a, b) : vaddq_##S(a, b))
#define KP_ARITH_NEON(S, T, VT, LANES)                                                                                    \
    static inline void kp_arith_##S##_neon(T *dst, const T *a, const T *b, int64_t n, int64_t op) {                       \
        int64_t i = 0;                                                                                                    \
        for (; i + 4 * LANES <= n; i += 4 * LANES) {                                                                      \
            VT x0 = vld1q_##S(a + i), x1 = vld1q_##S(a + i + LANES);                                                      \
            VT x2 = vld1q_##S(a + i + 2 * LANES), x3 = vld1q_##S(a + i + 3 * LANES);                                      \
            VT y0 = vld1q_##S(b + i), y1 = vld1q_##S(b + i + LANES);                                                      \
            VT y2 = vld1q_##S(b + i + 2 * LANES), y3 = vld1q_##S(b + i + 3 * LANES);                                      \
            vst1q_##S(dst + i, KP_ARITH_VEC(S, x0, y0));                                                                  \
            vst1q_##S(dst + i + LANES, KP_ARITH_VEC(S, x1, y1));                                                          \
            vst1q_##S(dst + i + 2 * LANES, KP_ARITH_VEC(S, x2, y2));                                                      \
            vst1q_##S(dst + i + 3 * LANES, KP_ARITH_VEC(S, x3, y3));                                                      \
        }                                                                                                                 \
        for (; i + LANES <= n; i += LANES) {                                                                              \
            VT x = vld1q_##S(a + i), y = vld1q_##S(b + i);                                                                \
            vst1q_##S(dst + i, KP_ARITH_VEC(S, x, y));                                                                    \
        }                                                                                                                 \
        kp_arith_##S##_scalar(dst + i, a + i, b + i, n - i, op);                                                          \
    }                                                                                                                     \
    static inline void kp_arith_const_##S##_neon(T *dst, const T *a, T c, int64_t n, int64_t op) {                        \
        const VT y = vdupq_n_##S(c);                                                                                      \
        int64_t i = 0;                                                                                                    \
        for (; i + 4 * LANES <= n; i += 4 * LANES) {                                                                      \
            VT x0 = vld1q_##S(a + i), x1 = vld1q_##S(a + i + LANES);                                                      \
            VT x2 = vld1q_##S(a + i + 2 * LANES), x3 = vld1q_##S(a + i + 3 * LANES);                                      \
            vst1q_##S(dst + i, KP_ARITH_VEC(S, x0, y));                                                                   \
            vst1q_##S(dst + i + LANES, KP_ARITH_VEC(S, x1, y));                                                           \
            vst1q_##S(dst + i + 2 * LANES, KP_ARITH_VEC(S, x2, y));                                                       \
            vst1q_##S(dst + i + 3 * LANES, KP_ARITH_VEC(S, x3, y));                                                       \
        }                                                                                                                 \
        for (; i + LANES <= n; i += LANES) {                                                                              \
            VT x = vld1q_##S(a + i);                                                                                      \
            vst1q_##S(dst + i, KP_ARITH_VEC(S, x, y));                                                                    \
        }                                                                                                                 \
        kp_arith_const_##S##_scalar(dst + i, a + i, c, n - i, op);                                                        \
    }
KP_ARITH_NEON(f32, float, float32x4_t, 4)
KP_ARITH_NEON(f64, double, float64x2_t, 2)
#endif

#if defined(__ARM_FEATURE_SVE)
#define KP_ARITH_SV(S, a, b)                                                                                              \
    (op == KP_ARITH_SUB ? svsub_##S##_x(pg, a, b) : op == KP_ARITH_MUL ? svmul_##S##_x(pg, a, b)                          \
     : op == KP_ARITH_DIV ? svdiv_##S##_x(pg, a, b) : svadd_##S##_x(pg, a, b))
#define KP_ARITH_SVE(S, T, VT, BITS, COUNT)                                                                               \
    static inline void kp_arith_##S##_sve(T *dst, const T *a, const T *b, int64_t n, int64_t op) {                        \
        for (uint64_t i = 0, end = n > 0 ? (uint64_t)n : 0; i < end; i += COUNT()) {                                      \
            svbool_t pg = svwhilelt_b##BITS(i, end);                                                                      \
            VT x = svld1_##S(pg, a + i), y = svld1_##S(pg, b + i);                                                        \
            svst1_##S(pg, dst + i, KP_ARITH_SV(S, x, y));                                                                 \
        }                                                                                                                 \
    }                                                                                                                     \
    static inline void kp_arith_const_##S##_sve(T *dst, const T *a, T c, int64_t n, int64_t op) {                         \
        const VT y = svdup_n_##S(c);                                                                                      \
        for (uint64_t i = 0, end = n > 0 ? (uint64_t)n : 0; i < end; i += COUNT()) {                                      \
            svbool_t pg = svwhilelt_b##BITS(i, end);                                                                      \
            VT x = svld1_##S(pg, a + i);                                                                                  \
            svst1_##S(pg, dst + i, KP_ARITH_SV(S, x, y));                                                                 \
        }                                                                                                                 \
    }
KP_ARITH_SVE(f32, float, svfloat32_t, 32, svcntw)
KP_ARITH_SVE(f64, double, svfloat64_t, 64, svcntd)
#endif

/* ---- Integer addition of one number to every element; the arithmetic wraps, so signed data uses it as well ---- */
#define KP_OFFSET_SCALAR(S, T)                                                                                            \
    static inline void kp_offset_##S##_scalar(T *dst, const T *a, T c, int64_t n) {                                       \
        for (int64_t i = 0; i < n; i++) dst[i] = (T)(a[i] + c);                                                           \
    }
KP_OFFSET_SCALAR(u32, uint32_t)
KP_OFFSET_SCALAR(u64, uint64_t)

#if defined(__ARM_NEON)
#define KP_OFFSET_NEON(S, T, VT, LANES)                                                                                   \
    static inline void kp_offset_##S##_neon(T *dst, const T *a, T c, int64_t n) {                                         \
        const VT y = vdupq_n_##S(c);                                                                                      \
        int64_t i = 0;                                                                                                    \
        for (; i + 4 * LANES <= n; i += 4 * LANES) {                                                                      \
            VT x0 = vld1q_##S(a + i), x1 = vld1q_##S(a + i + LANES);                                                      \
            VT x2 = vld1q_##S(a + i + 2 * LANES), x3 = vld1q_##S(a + i + 3 * LANES);                                      \
            vst1q_##S(dst + i, vaddq_##S(x0, y));                                                                         \
            vst1q_##S(dst + i + LANES, vaddq_##S(x1, y));                                                                 \
            vst1q_##S(dst + i + 2 * LANES, vaddq_##S(x2, y));                                                             \
            vst1q_##S(dst + i + 3 * LANES, vaddq_##S(x3, y));                                                             \
        }                                                                                                                 \
        for (; i + LANES <= n; i += LANES) vst1q_##S(dst + i, vaddq_##S(vld1q_##S(a + i), y));                            \
        kp_offset_##S##_scalar(dst + i, a + i, c, n - i);                                                                 \
    }
KP_OFFSET_NEON(u32, uint32_t, uint32x4_t, 4)
KP_OFFSET_NEON(u64, uint64_t, uint64x2_t, 2)
#endif

#if defined(__ARM_FEATURE_SVE)
#define KP_OFFSET_SVE(S, T, BITS, COUNT)                                                                                  \
    static inline void kp_offset_##S##_sve(T *dst, const T *a, T c, int64_t n) {                                          \
        for (uint64_t i = 0, end = n > 0 ? (uint64_t)n : 0; i < end; i += COUNT()) {                                      \
            svbool_t pg = svwhilelt_b##BITS(i, end);                                                                      \
            svst1_##S(pg, dst + i, svadd_n_##S##_x(pg, svld1_##S(pg, a + i), c));                                         \
        }                                                                                                                 \
    }
KP_OFFSET_SVE(u32, uint32_t, 32, svcntw)
KP_OFFSET_SVE(u64, uint64_t, 64, svcntd)
#endif

/* ---- Smallest and largest element in one pass ----
 * Both start from the first element, an empty input gives two zeros, and a NaN never replaces a bound. */
#define KP_BOUNDS_SCALAR(S, T)                                                                                            \
    typedef struct {                                                                                                      \
        T low, high;                                                                                                      \
    } kp_bounds_##S;                                                                                                      \
    static inline kp_bounds_##S kp_bounds_##S##_scalar(const T *a, int64_t n) {                                           \
        kp_bounds_##S r = {0, 0};                                                                                         \
        if (n > 0) r.low = r.high = a[0];                                                                                 \
        for (int64_t i = 1; i < n; i++) {                                                                                 \
            T v = a[i];                                                                                                   \
            if (v < r.low) r.low = v;                                                                                     \
            if (v > r.high) r.high = v;                                                                                   \
        }                                                                                                                 \
        return r;                                                                                                         \
    }
KP_BOUNDS_SCALAR(i32, int32_t)
KP_BOUNDS_SCALAR(u32, uint32_t)
KP_BOUNDS_SCALAR(i64, int64_t)
KP_BOUNDS_SCALAR(u64, uint64_t)
KP_BOUNDS_SCALAR(f32, float)
KP_BOUNDS_SCALAR(f64, double)

#if defined(__ARM_NEON)
#define KP_LOW_MINMAX(X, m, v) vminq_##X(m, v)
#define KP_HIGH_MINMAX(X, m, v) vmaxq_##X(m, v)
#define KP_LOW_COMPARE(X, m, v) vbslq_##X(vcgtq_##X(m, v), v, m)
#define KP_HIGH_COMPARE(X, m, v) vbslq_##X(vcgtq_##X(v, m), v, m)
/* Two independent pairs of running bounds hide the latency of the comparison. */
#define KP_BOUNDS_NEON(S, X, T, VT, LANES, LOW, HIGH)                                                                     \
    static inline kp_bounds_##S kp_bounds_##S##_neon(const T *a, int64_t n) {                                             \
        if (n < 2 * LANES) return kp_bounds_##S##_scalar(a, n);                                                           \
        VT l0 = vdupq_n_##X(a[0]), l1 = l0, h0 = l0, h1 = l0;                                                             \
        T lows[LANES], highs[LANES];                                                                                      \
        int64_t i = 0;                                                                                                    \
        for (; i + 2 * LANES <= n; i += 2 * LANES) {                                                                      \
            VT v0 = vld1q_##X(a + i), v1 = vld1q_##X(a + i + LANES);                                                      \
            l0 = LOW(X, l0, v0);                                                                                          \
            h0 = HIGH(X, h0, v0);                                                                                         \
            l1 = LOW(X, l1, v1);                                                                                          \
            h1 = HIGH(X, h1, v1);                                                                                         \
        }                                                                                                                 \
        if (i < n) {                                                                                                      \
            VT v0 = vld1q_##X(a + n - 2 * LANES), v1 = vld1q_##X(a + n - LANES);                                          \
            l0 = LOW(X, l0, v0);                                                                                          \
            h0 = HIGH(X, h0, v0);                                                                                         \
            l1 = LOW(X, l1, v1);                                                                                          \
            h1 = HIGH(X, h1, v1);                                                                                         \
        }                                                                                                                 \
        vst1q_##X(lows, LOW(X, l0, l1));                                                                                  \
        vst1q_##X(highs, HIGH(X, h0, h1));                                                                                \
        kp_bounds_##S r = {lows[0], highs[0]};                                                                            \
        for (int k = 1; k < LANES; k++) {                                                                                 \
            if (lows[k] < r.low) r.low = lows[k];                                                                         \
            if (highs[k] > r.high) r.high = highs[k];                                                                     \
        }                                                                                                                 \
        return r;                                                                                                         \
    }
KP_BOUNDS_NEON(i32, s32, int32_t, int32x4_t, 4, KP_LOW_MINMAX, KP_HIGH_MINMAX)
KP_BOUNDS_NEON(u32, u32, uint32_t, uint32x4_t, 4, KP_LOW_MINMAX, KP_HIGH_MINMAX)
KP_BOUNDS_NEON(i64, s64, int64_t, int64x2_t, 2, KP_LOW_COMPARE, KP_HIGH_COMPARE)
KP_BOUNDS_NEON(u64, u64, uint64_t, uint64x2_t, 2, KP_LOW_COMPARE, KP_HIGH_COMPARE)
KP_BOUNDS_NEON(f32, f32, float, float32x4_t, 4, KP_LOW_COMPARE, KP_HIGH_COMPARE)
KP_BOUNDS_NEON(f64, f64, double, float64x2_t, 2, KP_LOW_COMPARE, KP_HIGH_COMPARE)
#endif

#if defined(__ARM_FEATURE_SVE)
#define KP_SV_LOW_INT(X, m, v) svmin_##X##_m(pg, m, v)
#define KP_SV_HIGH_INT(X, m, v) svmax_##X##_m(pg, m, v)
#define KP_SV_LOW_FLOAT(X, m, v) svsel_##X(svcmplt_##X(pg, v, m), v, m)
#define KP_SV_HIGH_FLOAT(X, m, v) svsel_##X(svcmpgt_##X(pg, v, m), v, m)
#define KP_BOUNDS_SVE(S, X, T, VT, BITS, COUNT, LOW, HIGH)                                                                \
    static inline kp_bounds_##S kp_bounds_##S##_sve(const T *a, int64_t n) {                                              \
        if (n <= 0) return kp_bounds_##S##_scalar(a, n);                                                                  \
        VT low = svdup_n_##X(a[0]), high = low;                                                                           \
        for (uint64_t i = 0, end = (uint64_t)n; i < end; i += COUNT()) {                                                  \
            svbool_t pg = svwhilelt_b##BITS(i, end);                                                                      \
            VT v = svld1_##X(pg, a + i);                                                                                  \
            low = LOW(X, low, v);                                                                                         \
            high = HIGH(X, high, v);                                                                                      \
        }                                                                                                                 \
        kp_bounds_##S r = {svminv_##X(svptrue_b##BITS(), low), svmaxv_##X(svptrue_b##BITS(), high)};                      \
        return r;                                                                                                         \
    }
KP_BOUNDS_SVE(i32, s32, int32_t, svint32_t, 32, svcntw, KP_SV_LOW_INT, KP_SV_HIGH_INT)
KP_BOUNDS_SVE(u32, u32, uint32_t, svuint32_t, 32, svcntw, KP_SV_LOW_INT, KP_SV_HIGH_INT)
KP_BOUNDS_SVE(i64, s64, int64_t, svint64_t, 64, svcntd, KP_SV_LOW_INT, KP_SV_HIGH_INT)
KP_BOUNDS_SVE(u64, u64, uint64_t, svuint64_t, 64, svcntd, KP_SV_LOW_INT, KP_SV_HIGH_INT)
KP_BOUNDS_SVE(f32, f32, float, svfloat32_t, 32, svcntw, KP_SV_LOW_FLOAT, KP_SV_HIGH_FLOAT)
KP_BOUNDS_SVE(f64, f64, double, svfloat64_t, 64, svcntd, KP_SV_LOW_FLOAT, KP_SV_HIGH_FLOAT)
#endif

#endif /* KP_ELEMENTWISE_OPS_H */
