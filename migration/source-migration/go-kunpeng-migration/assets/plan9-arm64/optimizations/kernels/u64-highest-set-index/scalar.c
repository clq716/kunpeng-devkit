#include <stdint.h>

int64_t HighestSetIndex64Scalar(uint64_t value) {
    return value == 0 ? 64 : (int64_t)(63 - __builtin_clzll(value));
}
