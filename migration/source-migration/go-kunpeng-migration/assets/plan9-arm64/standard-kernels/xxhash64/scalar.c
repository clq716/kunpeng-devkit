/* XXH64 32-byte stripe updater (scalar 4-lane independent accumulators — optimal on ARM64).
 * Compatible with cespare/xxhash and klauspost/compress/zstd/internal/xxhash.
 * Signature: func writeBlocks(d *[4]uint64, b []byte) int  (returns bytes consumed, multiple of 32)
 */
#include <stdint.h>

static const uint64_t XXH_P1 = 11400714785074694791ULL;
static const uint64_t XXH_P2 = 14029467366897019727ULL;

static inline uint64_t xxh_rotl64(uint64_t x, int r) {
    return (x << r) | (x >> (64 - r));
}

static inline uint64_t xxh_round(uint64_t acc, uint64_t inp) {
    acc += inp * XXH_P2;
    acc = xxh_rotl64(acc, 31);
    return acc * XXH_P1;
}

int64_t xxhash64_blocks_scalar(uint64_t *v, const uint8_t *p, int64_t n) {
    if (n < 32) return 0;
    uint64_t v1 = v[0], v2 = v[1], v3 = v[2], v4 = v[3];
    int64_t i = 0;
    for (; i + 32 <= n; i += 32) {
        uint64_t w0, w1, w2, w3;
        __builtin_memcpy(&w0, p + i, 8);
        __builtin_memcpy(&w1, p + i + 8, 8);
        __builtin_memcpy(&w2, p + i + 16, 8);
        __builtin_memcpy(&w3, p + i + 24, 8);
        v1 = xxh_round(v1, w0);
        v2 = xxh_round(v2, w1);
        v3 = xxh_round(v3, w2);
        v4 = xxh_round(v4, w3);
    }
    v[0] = v1; v[1] = v2; v[2] = v3; v[3] = v4;
    return i;
}
