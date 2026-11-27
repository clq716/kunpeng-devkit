#include <stdint.h>

int64_t LowestSetIndex64Scalar(uint64_t value) {
    return value == 0 ? 64 : (int64_t)__builtin_ctzll(value);
}
