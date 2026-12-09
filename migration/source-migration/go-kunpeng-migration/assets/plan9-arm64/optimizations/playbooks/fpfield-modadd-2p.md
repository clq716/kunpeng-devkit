# Playbook: 素数域半约简模加的掩码化条件修正（`fpfield-modadd-2p`）

> 适用形态：函数名含 `addP<位宽>`（如 addp503、addp751），签名为三个定宽 limb 数组输出 `z = x + y` 模约简，纯 Go 回退是 `bits.Add64` 主加链、减去倍模数、再 `mask := uint64(0 - carry)` 条件加回；汇编为 `ADDQ/ADCQ` 或 `ADDS/ADCS/ADC` 加 `SUBQ/SBBQ` 或 `SUBS/SBCS/SBC` 链。常见于蒙哥马利形式素数域（503/751 位等固定宽度）的外层加减法。

## 1. x86 到 ARM64 的映射

1. 主加链 `ADDQ/ADCQ` 对应 `ADDS/ADCS`，最后一个 limb 用 `ADC` 丢弃进位输出；减法链 `SUBQ/SBBQ` 对应 `SUBS/SBCS/SBC`（见 `atoms/isa-mapping.csv` S25、S27、S32、S33、S66）。
2. 借位转全 1 掩码有三种等价写法：amd64 `SBBQ $0, reg`；arm64 `SBC ZR, ZR, reg`；C 写法 `mask = 0 - borrow`。掩码语义统一为“借位发生则全 1”。
3. 条件加回：倍模数常量逐 limb AND 掩码后走进位链相加，掩码为 0 时整链等于加 0，全程无分支（`kp_fp_add_masked_chain_u64`）。
4. 稀疏模数的汇编会复用字值相等的寄存器（倍模数多个 limb 相同或为 0）；通用实现直接读倍模数常量数组，稀疏性优化留给按模数特化的档位。
5. 常量时间选择用 `CSEL`（arm64）或 AND 掩码（amd64），见 S64/S99；选择值必须先归一化为全 1/全 0 掩码（`kp_fp_nonzero_mask_u64`），任意非 0 选择值都要能正确选中，不能只处理 0/1。
6. ARM64 上用 `LDP/STP` 成对读写（一次 2 limb），并把配对加载与进位运算交错以隐藏进位链延迟。

## 2. 档位设计

- 仅保留 scalar 档并标记 `no_vectorize`：每个 limb 的写回依赖上一 limb 的进位或借位，SIMD 无法沿 64 位 lane 传播进位，向量化只会增加跨 lane 搬运。
- 上游演进沉淀两条通用做法：热路径去堆分配，调用方拥有缓冲并原地写 `z`（上游协议级基准曾降约 9% 耗时）；固定位宽用宏生成薄包装（见 `optimizations/skeletons/fpfield-modadd-fixed/skeleton.h`），编译器展开成直线进位链，形状与手写汇编一致。
- 920B 验收做 scalar 差分与保护页校验即可，不需要额外硬件特性档位。

## 3. 边界与校验

- 半约简前提：`0 <= x,y < 2p` 且 `4p <= 2^(64n)`（最高 limb 留至少 2 bit 余量），此时主加与修正加回的进位输出恒为 0；紧到余量不足的模数不适用本原语，须按负例处理。
- `x+y < 2p`（借位路径，加回倍模数）与 `x+y >= 2p`（修正路径，直接取差）都必须覆盖；`x = y = 2p-1` 覆盖全链进位；`x+y` 恰为 `2p` 时结果为 0 且无借位。
- `z` 与 `x` 或 `y` 完全重叠（原地）合法：每个 limb 先读后写；差分测试必须包含别名场景；倍模数数组只读。
- 输入未半约简属违约输入，差分 oracle 必须生成合法输入，违约输入行为不定义。
- 秘密相关选择必须走常量时间 cmov：上游曾因异常输入（全 0 代表元）在寄存器中留下全零值继续扩散的侧信道，修复方式是在选择点引入常量时间条件覆盖，该教训通用化为“选择点必须掩码化”。

## 4. 复用边界与背景教训

- 源家族服务的是一条基于超奇异同源的密钥封装协议，该协议已于 2022 年被公开密码分析攻破并从标准进程下线。本资产只沉淀 n-limb 素数域半约简模加这一层通用域算术，供任何蒙哥马利形式素数域或一般大数模运算复用；不得用于重建原协议构造，也不要假设倍模数常量数组对应某个特定素数。

## 5. 关联资产

- kernel：`optimizations/kernels/fpfield-modadd-2p`（变长通用循环）。
- skeleton：`optimizations/skeletons/fpfield-modadd-fixed`（固定位宽宏包装）。
- primitives：`crypto_storage_ops.h` 的 `kp_fp_add_chain_u64`、`kp_fp_sub_chain_u64`、`kp_fp_borrow_mask_u64`、`kp_fp_nonzero_mask_u64`、`kp_fp_add_masked_chain_u64`、`kp_fp_modadd_2p_u64`、`kp_fp_cmov_u64`。
- 兄弟算子：`fpfield-wideadd-2p`（双倍宽 FpX2 加法，独立 kernel，match_rules 双向互斥，见 manifest.json 的 merge_hints）。
