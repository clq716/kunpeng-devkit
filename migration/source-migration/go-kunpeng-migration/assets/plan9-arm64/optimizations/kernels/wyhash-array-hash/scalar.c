/* wyhash-array-hash scalar-only kernel.
 * Element-wise keyed wyhash over strided arrays, one 64-bit hash per element.
 * Semantics of the pure-Go reference:
 *   mix(m, x)  = lo ^ hi of the 64x64 -> 128 product x * m
 *   Hash32     = mix(m5^4,  mix(v^m2, v^seed^m1))
 *   Hash64     = mix(m5^8,  mix(v^m2, v^seed^m1))
 *   Hash128    = mix(m5^16, mix(lo^m2, hi^seed^m1))   (16-byte element, LE halves)
 * The 64x64 wide product uses a 32-bit-limb split so the code stays inside
 * the portable subset; no __int128 dependency at the call boundary. */
#include <stdint.h>

#define WY_M1 UINT64_C(0xa0761d6478bd642f)
#define WY_M2 UINT64_C(0xe7037ed1a0b428db)
#define WY_M5 UINT64_C(0x1d8e4e27c47d124f)

static void kp_wy_mul_wide(uint64_t a, uint64_t b, uint64_t *lo, uint64_t *hi)
{
    uint32_t a0 = (uint32_t)a, a1 = (uint32_t)(a >> 32);
    uint32_t b0 = (uint32_t)b, b1 = (uint32_t)(b >> 32);
    uint64_t p00 = (uint64_t)a0 * b0;
    uint64_t p01 = (uint64_t)a0 * b1;
    uint64_t p10 = (uint64_t)a1 * b0;
    uint64_t mid = (p00 >> 32) + (uint64_t)(uint32_t)p01 + (uint64_t)(uint32_t)p10;
    *lo = ((mid & 0xffffffffULL) << 32) | (p00 & 0xffffffffULL);
    *hi = (uint64_t)a1 * b1 + (p01 >> 32) + (p10 >> 32) + (mid >> 32);
}

static uint64_t kp_wy_mix(uint64_t a, uint64_t b)
{
    uint64_t lo, hi;
    kp_wy_mul_wide(a, b, &lo, &hi);
    return lo ^ hi;
}

static uint64_t kp_wy_ld64(const uint8_t *p)
{
    uint64_t v;
    __builtin_memcpy(&v, p, 8);
    return v;
}

static uint32_t kp_wy_ld32(const uint8_t *p)
{
    uint32_t v;
    __builtin_memcpy(&v, p, 4);
    return v;
}

void kp_wyhash_array_hash_u32(uint64_t *hashes, int64_t hashes_len,
                              const uint8_t *values, int64_t values_len,
                              int64_t stride, uint64_t seed)
{
    int64_t by_elem = stride > 0 ? values_len / stride : 0;
    int64_t n = hashes_len < by_elem ? hashes_len : by_elem;
    uint64_t mix_seed = seed ^ WY_M1;
    uint64_t mult = WY_M5 ^ 4;
    for (int64_t i = 0; i < n; i++) {
        uint64_t v = (uint64_t)kp_wy_ld32(values + i * stride);
        hashes[i] = kp_wy_mix(mult, kp_wy_mix(v ^ WY_M2, v ^ mix_seed));
    }
}

static void kp_wyhash_array_hash_u64(uint64_t *hashes, int64_t hashes_len,
                              const uint8_t *values, int64_t values_len,
                              int64_t stride, uint64_t seed)
{
    int64_t by_elem = stride > 0 ? values_len / stride : 0;
    int64_t n = hashes_len < by_elem ? hashes_len : by_elem;
    uint64_t mix_seed = seed ^ WY_M1;
    uint64_t mult = WY_M5 ^ 8;
    for (int64_t i = 0; i < n; i++) {
        uint64_t v = kp_wy_ld64(values + i * stride);
        hashes[i] = kp_wy_mix(mult, kp_wy_mix(v ^ WY_M2, v ^ mix_seed));
    }
}

static void kp_wyhash_array_hash_u128(uint64_t *hashes, int64_t hashes_len,
                               const uint8_t *values, int64_t values_len,
                               int64_t stride, uint64_t seed)
{
    int64_t by_elem = stride > 0 ? values_len / stride : 0;
    int64_t n = hashes_len < by_elem ? hashes_len : by_elem;
    uint64_t mix_seed = seed ^ WY_M1;
    uint64_t mult = WY_M5 ^ 16;
    for (int64_t i = 0; i < n; i++) {
        const uint8_t *p = values + i * stride;
        uint64_t lo = kp_wy_ld64(p);
        uint64_t hi = kp_wy_ld64(p + 8);
        hashes[i] = kp_wy_mix(mult, kp_wy_mix(lo ^ WY_M2, hi ^ mix_seed));
    }
}
