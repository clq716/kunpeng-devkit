#include <stdint.h>

/* Each cursor can be unaligned. Volatile preserves the order of the two loads. */
typedef uint64_t unaligned_word __attribute__((aligned(1), may_alias));

int64_t WindowPrefixEndScalar(const uint8_t *src, int64_t src_len, int64_t i, int64_t j) {
    const uintptr_t base = (uintptr_t)src;
    const uintptr_t end = base + (uintptr_t)src_len;
    uintptr_t left = base + (uintptr_t)i;
    uintptr_t right = base + (uintptr_t)j;

    while (right <= end - 8) {
        const uint64_t a = *(const volatile unaligned_word *)left;
        const uint64_t b = *(const volatile unaligned_word *)right;
        const uint64_t diff = a ^ b;
        if (diff != 0) {
            return (int64_t)(right - base + (__builtin_ctzll(diff) >> 3));
        }
        left += 8;
        right += 8;
    }
    while (right < end) {
        const uint8_t a = *(const volatile uint8_t *)left;
        const uint8_t b = *(const volatile uint8_t *)right;
        if (a != b) {
            break;
        }
        ++left;
        ++right;
    }
    return (int64_t)(right - base);
}
