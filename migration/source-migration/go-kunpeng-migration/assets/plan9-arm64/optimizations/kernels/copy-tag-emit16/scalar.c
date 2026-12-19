#include <stdint.h>

/* A single unaligned halfword store on little-endian ARM64. The regular
 * byte-pair helper does not preserve the width or order of volatile stores. */
typedef uint16_t unaligned_le16 __attribute__((aligned(1), may_alias));

static inline void emit_long(volatile uint8_t *p, uint8_t tag, uint16_t off) {
    p[0] = tag;
    *(volatile unaligned_le16 *)(p + 1) = off;
}

int64_t EmitCopy16Scalar(uint8_t *dst, int64_t dst_len, int64_t offset, int64_t length) {
    /* The caller provides enough writable storage, even for a short slice. */
    (void)dst_len;
    volatile uint8_t *p = dst;
    uint32_t n = (uint32_t)length;
    uint32_t off = (uint32_t)offset;
    while ((int32_t)n >= 68) {
        emit_long(p, 0xfe, (uint16_t)off);
        p += 3;
        n -= 64u;
    }
    if ((int32_t)n > 64) {
        emit_long(p, 0xee, (uint16_t)off);
        p += 3;
        n -= 60u;
    }
    if ((int32_t)n < 12 && (int32_t)off < 2048) {
        p[1] = (uint8_t)off;
        p[0] = (uint8_t)(((off >> 8) << 5) | ((n - 4u) << 2) | 1u);
        return (p - dst) + 2;
    }
    emit_long(p, (uint8_t)(((n - 1u) << 2) | 2u), (uint16_t)off);
    return (p - dst) + 3;
}
