/* XXH64 single-call leaf kernel (seed=0): 4-lane stripe loop + inline 0..31B tail + avalanche.
 * Eliminates Go dispatch glue and small-input call overhead on 0B..256B payloads.
 * Signature: func Sum64XXH64(p []byte) uint64
 */
#include <stdint.h>

static const uint64_t XXH_P1 = 11400714785074694791ULL;
static const uint64_t XXH_P2 = 14029467366897019727ULL;
static const uint64_t XXH_P3 = 1609587929392839161ULL;
static const uint64_t XXH_P4 = 9650029242287828579ULL;
static const uint64_t XXH_P5 = 2870177450012600261ULL;

static inline uint64_t xxh_ld64(const uint8_t *p, int64_t off) {
    uint64_t v;
    __builtin_memcpy(&v, p + off, 8);
    return v;
}

static inline uint32_t xxh_ld32(const uint8_t *p, int64_t off) {
    uint32_t v;
    __builtin_memcpy(&v, p + off, 4);
    return v;
}

static inline uint64_t xxh_rotl64(uint64_t x, int r) {
    return (x << r) | (x >> (64 - r));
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
    int64_t i = 0;

    if (n >= 32) {
        uint64_t v1 = XXH_P1 + XXH_P2;
        uint64_t v2 = XXH_P2;
        uint64_t v3 = 0;
        uint64_t v4 = 0ULL - XXH_P1;
        for (; i + 32 <= n; i += 32) {
            v1 = xxh_round(v1, xxh_ld64(p, i));
            v2 = xxh_round(v2, xxh_ld64(p, i + 8));
            v3 = xxh_round(v3, xxh_ld64(p, i + 16));
            v4 = xxh_round(v4, xxh_ld64(p, i + 24));
        }
        h = xxh_rotl64(v1, 1) + xxh_rotl64(v2, 7) + xxh_rotl64(v3, 12) + xxh_rotl64(v4, 18);
        h = xxh_merge_round(h, v1);
        h = xxh_merge_round(h, v2);
        h = xxh_merge_round(h, v3);
        h = xxh_merge_round(h, v4);
    } else {
        h = XXH_P5;
    }

    h += (uint64_t)n;

    for (; i + 8 <= n; i += 8) {
        uint64_t k1 = xxh_round(0, xxh_ld64(p, i));
        h ^= k1;
        h = xxh_rotl64(h, 27) * XXH_P1 + XXH_P4;
    }
    if (i + 4 <= n) {
        h ^= (uint64_t)xxh_ld32(p, i) * XXH_P1;
        h = xxh_rotl64(h, 23) * XXH_P2 + XXH_P3;
        i += 4;
    }
    for (; i < n; i++) {
        h ^= (uint64_t)p[i] * XXH_P5;
        h = xxh_rotl64(h, 11) * XXH_P1;
    }

    h ^= h >> 33;
    h *= XXH_P2;
    h ^= h >> 29;
    h *= XXH_P3;
    h ^= h >> 32;
    return h;
}
