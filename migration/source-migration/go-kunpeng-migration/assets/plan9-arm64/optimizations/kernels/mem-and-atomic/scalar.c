/* 原子 fetch-and。32 位与 64 位共用宏，当前导出 64 位入口。
 * 保留 __ATOMIC_SEQ_CST。独占存储失败须从加载重试。
 * 若目标支持 LSE，LDCLR 需要按同位宽逐位取反的 ~mask。
 */
#include <stdint.h>

#if defined(__GNUC__) || defined(__clang__)
#define KP_AND_MAYBE_UNUSED __attribute__((unused))
#else
#define KP_AND_MAYBE_UNUSED
#endif

#define KP_AND_DEFINE_WIDTH(width_tag, cell_type)                          \
    static KP_AND_MAYBE_UNUSED cell_type                                   \
    kp_and_##width_tag##_impl(cell_type *cell, cell_type mask) {           \
        return __atomic_fetch_and(cell, mask, __ATOMIC_SEQ_CST);           \
    }

KP_AND_DEFINE_WIDTH(u32, uint32_t)
KP_AND_DEFINE_WIDTH(u64, uint64_t)

/* cell 必须按 8 字节对齐。原子写入 old & mask 并返回 old。
 * mask 的 1 位保留原位，0 位清零。全 1 仍须执行原子读改写。
 */
uint64_t kp_and_u64_cell(uint64_t *cell, uint64_t mask) {
    return kp_and_u64_impl(cell, mask);
}
