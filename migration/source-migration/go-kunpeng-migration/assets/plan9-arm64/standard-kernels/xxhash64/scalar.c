/* XXH64 32-byte stripe updater (scalar 4-lane pointer-advance loop — optimal on ARM64).
 * Compatible with standard Go XXH64 streaming digest API.
 * Signature: func writeBlocks(d *[4]uint64, b []byte) int  (returns bytes consumed, multiple of 32)
 */
#include <stdint.h>

static const uint64_t XXH_P1 = 11400714785074694791ULL;
static const uint64_t XXH_P2 = 14029467366897019727ULL;

static inline uint64_t xxh_ld64(const uint8_t *p) {
    uint64_t v;
    __builtin_memcpy(&v, p, 8);
    return v;
}

static inline uint64_t xxh_rotl64(uint64_t x, int r) {
#if defined(__clang__) && __has_builtin(__builtin_rotateleft64)
    return __builtin_rotateleft64(x, (uint64_t)r);
#else
    return (x << r) | (x >> (64 - r));
#endif
}

static inline uint64_t xxh_round(uint64_t acc, uint64_t inp) {
    acc += inp * XXH_P2;
    acc = xxh_rotl64(acc, 31);
    return acc * XXH_P1;
}

int64_t xxhash64_blocks_scalar(uint64_t *v, const uint8_t *p, int64_t n) {
    if (n < 32) return 0;
    const uint8_t *cur = p;
    const uint8_t *limit = p + (n - 32);
    uint64_t v1 = v[0], v2 = v[1], v3 = v[2], v4 = v[3];
    do {
        v1 = xxh_round(v1, xxh_ld64(cur));
        v2 = xxh_round(v2, xxh_ld64(cur + 8));
        v3 = xxh_round(v3, xxh_ld64(cur + 16));
        v4 = xxh_round(v4, xxh_ld64(cur + 24));
        cur += 32;
    } while (cur <= limit);
    v[0] = v1; v[1] = v2; v[2] = v3; v[3] = v4;
    return (int64_t)(cur - p);
}
