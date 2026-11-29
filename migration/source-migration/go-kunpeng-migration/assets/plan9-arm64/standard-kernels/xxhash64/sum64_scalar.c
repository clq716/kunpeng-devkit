/* XXH64 single-call leaf kernel (seed=0): early short-input branch + pointer-advance 32B loop + avalanche.
 * Avoids 4-lane accumulator preloads when n < 32 and cuts stripe loop induction overhead on ARM64.
 * Signature: func Sum64XXH64(p []byte) uint64
 */
#include <stdint.h>

static const uint64_t XXH_P1 = 11400714785074694791ULL;
static const uint64_t XXH_P2 = 14029467366897019727ULL;
static const uint64_t XXH_P3 = 1609587929392839161ULL;
static const uint64_t XXH_P4 = 9650029242287828579ULL;
static const uint64_t XXH_P5 = 2870177450012600261ULL;

static inline uint64_t xxh_ld64(const uint8_t *p) {
    uint64_t v;
    __builtin_memcpy(&v, p, 8);
    return v;
}

static inline uint32_t xxh_ld32(const uint8_t *p) {
    uint32_t v;
    __builtin_memcpy(&v, p, 4);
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

static inline uint64_t xxh_merge_round(uint64_t acc, uint64_t val) {
    val = xxh_round(0, val);
    acc ^= val;
    return acc * XXH_P1 + XXH_P4;
}

uint64_t xxhash64_sum64_scalar(const uint8_t *p, int64_t n) {
    uint64_t h;
    int64_t rem;

    if (n < 32) {
        h = XXH_P5 + (uint64_t)n;
        rem = n;
    } else {
        const uint8_t *limit = p + (n - 32);
        uint64_t v1 = XXH_P1 + XXH_P2;
        uint64_t v2 = XXH_P2;
        uint64_t v3 = 0;
        uint64_t v4 = 0ULL - XXH_P1;
        do {
            v1 = xxh_round(v1, xxh_ld64(p));
            v2 = xxh_round(v2, xxh_ld64(p + 8));
            v3 = xxh_round(v3, xxh_ld64(p + 16));
            v4 = xxh_round(v4, xxh_ld64(p + 24));
            p += 32;
        } while (p <= limit);
        h = xxh_rotl64(v1, 1) + xxh_rotl64(v2, 7) + xxh_rotl64(v3, 12) + xxh_rotl64(v4, 18);
        h = xxh_merge_round(h, v1);
        h = xxh_merge_round(h, v2);
        h = xxh_merge_round(h, v3);
        h = xxh_merge_round(h, v4);
        h += (uint64_t)n;
        rem = n & 31;
    }

    while (rem >= 8) {
        h ^= xxh_round(0, xxh_ld64(p));
        h = xxh_rotl64(h, 27) * XXH_P1 + XXH_P4;
        p += 8;
        rem -= 8;
    }
    if (rem >= 4) {
        h ^= (uint64_t)xxh_ld32(p) * XXH_P1;
        h = xxh_rotl64(h, 23) * XXH_P2 + XXH_P3;
        p += 4;
        rem -= 4;
    }
    while (rem > 0) {
        h ^= (uint64_t)(*p++) * XXH_P5;
        h = xxh_rotl64(h, 11) * XXH_P1;
        rem--;
    }

    h ^= h >> 33;
    h *= XXH_P2;
    h ^= h >> 29;
    h *= XXH_P3;
    h ^= h >> 32;
    return h;
}
