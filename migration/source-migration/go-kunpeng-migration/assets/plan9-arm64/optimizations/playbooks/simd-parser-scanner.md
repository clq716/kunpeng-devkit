# Playbook: SIMD 文本与协议字节扫描（`simd-parser-scanner`）

> 适用形态：JSON 结构字符、HTTP/CSV 分隔符、UTF-8 校验、字节查找与计数等需高吞吐扫描的 Go 热路径。

## 1. 宿主解耦约定

1. Go 侧保留切片越界检查与状态对象写回；汇编只传扁平字节指针、长度与状态输出指针（零 GC 指针写回）。
2. 所有向量扫描必须在 `[src, src + len)` 内精确停步，禁止依赖尾余量越界读（除非宿主契约显式承诺并经独立档隔离）。

## 2. 鲲鹏 / ARM64 优化要点

1. 替代 x86 `PMOVMSKB`：使用 `simd_scan_ops.h` 的 `kp_movemask_neon`（`vshrn_n_u16` 取每字节高 4 位压进 64 位 GPR），再用 `__builtin_ctzll(m) >> 2` 提取命中偏移（仅 `vshrn` + `fmov` 两条向量微操作）。
2. 多字符集合分类：使用 `kp_classify_nibble_tbl_neon` 双半字节 `vqtbl1q_u8` 查表一次判断多类结构符（空白、引号、转义、逗号），替代多轮 `vceqq` 拼接。
3. 计数与位图统计：`CountByte` 用 255 轮分块 8 位累加后一次水平求和（`kp_count_byte_neon`），`Popcount` 用 64B 展开 `vcntq_u8`（`kp_popcount_neon`）或 SVE VLA 归约。
4. SVE 适用性：阶段 4 优先按算子先验直出 `neon` 等默认档位；高吞吐计数、查找、多字节比较与列式过滤若在阶段 5 ABBA 实测未占优，再补测 `sve` 档对比；短输入（`< 64B`）通过 Go 侧内联/标量快路径规避调用开销。

## 3. 差分验证与基准验收

- 独立 Oracle：与纯 Go 扫描逐偏移、逐返回掩码差分，覆盖长度 `0..131` 全部对齐偏移、`len == VL ± 1` 与 `>= 1MiB` 梯级，并强制运行 `PROT_NONE` 尾保护页测试。
- 正例（Good）：使用 `kp_classify_nibble_tbl_neon` + `kp_movemask_neon`，避免热循环内 NEON/GPR 跨域搬运与栈溢出（核对 `stack_usage` 与 `-Rpass` 诊断）。
- 反例（Bad）：热循环里逐元素写 `u8x16` 回栈再标量遍历，或未作保护页检查直接对齐 16/64B 向前越界读。
