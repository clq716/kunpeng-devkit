#include <stdint.h>
#include <arm_neon.h>

static const uint32_t SHA256_K[64] = {
    0x428a2f98u, 0x71374491u, 0xb5c0fbcfu, 0xe9b5dba5u,
    0x3956c25bu, 0x59f111f1u, 0x923f82a4u, 0xab1c5ed5u,
    0xd807aa98u, 0x12835b01u, 0x243185beu, 0x550c7dc3u,
    0x72be5d74u, 0x80deb1feu, 0x9bdc06a7u, 0xc19bf174u,
    0xe49b69c1u, 0xefbe4786u, 0x0fc19dc6u, 0x240ca1ccu,
    0x2de92c6fu, 0x4a7484aau, 0x5cb0a9dcu, 0x76f988dau,
    0x983e5152u, 0xa831c66du, 0xb00327c8u, 0xbf597fc7u,
    0xc6e00bf3u, 0xd5a79147u, 0x06ca6351u, 0x14292967u,
    0x27b70a85u, 0x2e1b2138u, 0x4d2c6dfcu, 0x53380d13u,
    0x650a7354u, 0x766a0abbu, 0x81c2c92eu, 0x92722c85u,
    0xa2bfe8a1u, 0xa81a664bu, 0xc24b8b70u, 0xc76c51a3u,
    0xd192e819u, 0xd6990624u, 0xf40e3585u, 0x106aa070u,
    0x19a4c116u, 0x1e376c08u, 0x2748774cu, 0x34b0bcb5u,
    0x391c0cb3u, 0x4ed8aa4au, 0x5b9cca4fu, 0x682e6ff3u,
    0x748f82eeu, 0x78a5636fu, 0x84c87814u, 0x8cc70208u,
    0x90befffau, 0xa4506cebu, 0xbef9a3f7u, 0xc67178f2u,
};

#define SHA256_4ROUNDS(m, kidx) do { \
    uint32x4_t _wk = vaddq_u32((m), vld1q_u32(SHA256_K + (kidx))); \
    uint32x4_t _prev = abcd; \
    abcd = vsha256hq_u32(abcd, efgh, _wk); \
    efgh = vsha256h2q_u32(efgh, _prev, _wk); \
} while (0)

#define SHA256_SCHED(m0, m1, m2, m3) do { \
    (m0) = vsha256su1q_u32(vsha256su0q_u32((m0), (m1)), (m2), (m3)); \
} while (0)

void kp_sha256_block_hw_sha2(uint32_t *state, const uint8_t *src, int64_t slen) {
    uint32x4_t abcd = vld1q_u32(state);
    uint32x4_t efgh = vld1q_u32(state + 4);

    for (int64_t off = 0; off + 64 <= slen; off += 64) {
        uint32x4_t abcd0 = abcd;
        uint32x4_t efgh0 = efgh;

        uint32x4_t m0 = vreinterpretq_u32_u8(vrev32q_u8(vld1q_u8(src + off)));
        uint32x4_t m1 = vreinterpretq_u32_u8(vrev32q_u8(vld1q_u8(src + off + 16)));
        uint32x4_t m2 = vreinterpretq_u32_u8(vrev32q_u8(vld1q_u8(src + off + 32)));
        uint32x4_t m3 = vreinterpretq_u32_u8(vrev32q_u8(vld1q_u8(src + off + 48)));

        SHA256_4ROUNDS(m0, 0);  SHA256_SCHED(m0, m1, m2, m3);
        SHA256_4ROUNDS(m1, 4);  SHA256_SCHED(m1, m2, m3, m0);
        SHA256_4ROUNDS(m2, 8);  SHA256_SCHED(m2, m3, m0, m1);
        SHA256_4ROUNDS(m3, 12); SHA256_SCHED(m3, m0, m1, m2);

        SHA256_4ROUNDS(m0, 16); SHA256_SCHED(m0, m1, m2, m3);
        SHA256_4ROUNDS(m1, 20); SHA256_SCHED(m1, m2, m3, m0);
        SHA256_4ROUNDS(m2, 24); SHA256_SCHED(m2, m3, m0, m1);
        SHA256_4ROUNDS(m3, 28); SHA256_SCHED(m3, m0, m1, m2);

        SHA256_4ROUNDS(m0, 32); SHA256_SCHED(m0, m1, m2, m3);
        SHA256_4ROUNDS(m1, 36); SHA256_SCHED(m1, m2, m3, m0);
        SHA256_4ROUNDS(m2, 40); SHA256_SCHED(m2, m3, m0, m1);
        SHA256_4ROUNDS(m3, 44); SHA256_SCHED(m3, m0, m1, m2);

        SHA256_4ROUNDS(m0, 48);
        SHA256_4ROUNDS(m1, 52);
        SHA256_4ROUNDS(m2, 56);
        SHA256_4ROUNDS(m3, 60);

        abcd = vaddq_u32(abcd, abcd0);
        efgh = vaddq_u32(efgh, efgh0);
    }

    vst1q_u32(state, abcd);
    vst1q_u32(state + 4, efgh);
}
