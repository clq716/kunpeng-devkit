/* XXH32 single-call leaf kernel (seed=0): early short-input branch + 16B stripe loop + avalanche.
 * Matches the reference schedule: four 32-bit lane accumulators over 16-byte stripes, then
 * h += n + rol1(v1)+rol7(v2)+rol12(v3)+rol18(v4), 4-byte and 1-byte tails, 3-step avalanche.
 * Signature: func Sum32XXH32(p []byte) uint32
 */
#include <stdint.h>

static const uint32_t XXH32_P1 = 2654435761U;
static const uint32_t XXH32_P2 = 2246822519U;
static const uint32_t XXH32_P3 = 3266489917U;
static const uint32_t XXH32_P4 = 668265263U;
static const uint32_t XXH32_P5 = 374761393U;

static inline uint32_t xxh32_ld32(const uint8_t *p) {
    uint32_t v;
    __builtin_memcpy(&v, p, 4);
    return v;
}

static inline uint32_t xxh32_rotl32(uint32_t x, int r) {
#if defined(__clang__) && __has_builtin(__builtin_rotateleft32)
    return __builtin_rotateleft32(x, (uint32_t)r);
#else
    return (x << r) | (x >> (32 - r));
#endif
}

static inline uint32_t xxh32_round(uint32_t acc, uint32_t inp) {
    acc += inp * XXH32_P2;
    acc = xxh32_rotl32(acc, 13);
    return acc * XXH32_P1;
}

uint32_t xxhash32_sum32_scalar(const uint8_t *p, int64_t n) {
    uint32_t h;
    int64_t rem;

    if (n < 16) {
        h = XXH32_P5 + (uint32_t)n;
        rem = n;
    } else {
        const uint8_t *limit = p + (n - 16);
        uint32_t v1 = XXH32_P1 + XXH32_P2;
        uint32_t v2 = XXH32_P2;
        uint32_t v3 = 0;
        uint32_t v4 = 0U - XXH32_P1;
        do {
            v1 = xxh32_round(v1, xxh32_ld32(p));
            v2 = xxh32_round(v2, xxh32_ld32(p + 4));
            v3 = xxh32_round(v3, xxh32_ld32(p + 8));
            v4 = xxh32_round(v4, xxh32_ld32(p + 12));
            p += 16;
        } while (p <= limit);
        h = xxh32_rotl32(v1, 1) + xxh32_rotl32(v2, 7) + xxh32_rotl32(v3, 12) + xxh32_rotl32(v4, 18);
        h += (uint32_t)n;
        rem = n & 15;
    }

    while (rem >= 4) {
        h += xxh32_ld32(p) * XXH32_P3;
        h = xxh32_rotl32(h, 17) * XXH32_P4;
        p += 4;
        rem -= 4;
    }
    while (rem > 0) {
        h += (uint32_t)(*p++) * XXH32_P5;
        h = xxh32_rotl32(h, 11) * XXH32_P1;
        rem--;
    }

    h ^= h >> 15;
    h *= XXH32_P2;
    h ^= h >> 13;
    h *= XXH32_P3;
    h ^= h >> 16;
    return h;
}
