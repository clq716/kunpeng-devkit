/* 原子 fetch-or。32 位与 64 位共用宏，当前导出 32 位入口。
 * 保留 __ATOMIC_SEQ_CST。独占存储失败须从加载重试。
 * 若目标支持 LSE，LDSET 直接使用 val，禁止取反。
 */
#include <stdint.h>

#if defined(__GNUC__) || defined(__clang__)
#define KP_OR_MAYBE_UNUSED __attribute__((unused))
#else
#define KP_OR_MAYBE_UNUSED
#endif

#define KP_OR_DEFINE_WIDTH(width_tag, cell_type)                           \
    static KP_OR_MAYBE_UNUSED cell_type                                    \
    kp_or_##width_tag##_impl(cell_type *cell, cell_type val) {             \
        return __atomic_fetch_or(cell, val, __ATOMIC_SEQ_CST);             \
    }

KP_OR_DEFINE_WIDTH(u32, uint32_t)
KP_OR_DEFINE_WIDTH(u64, uint64_t)

/* cell 必须按 4 字节对齐。原子写入 old | val 并返回 old。
 * val 的 1 位置位，0 位保留原位。全 0 仍须执行原子读改写。
 */
uint32_t kp_or_u32_cell(uint32_t *cell, uint32_t val) {
    return kp_or_u32_impl(cell, val);
}
