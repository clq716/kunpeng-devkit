# Playbook: 双倍宽域减法的借位掩码化素数回补（`fpfield-widesub-p`）

> 适用形态：函数名含 `sulP<位宽>`（如 sulp503、sulp751），签名为 `z, x, y *FpX2` 三个双倍宽（2n limb）数组输出 `z = x - y`。纯 Go 回退是 `bits.Sub64` 全宽借位链后 `mask := 0 - borrow`，再把素数 `P[i] & mask` 逐 limb 加进高半段（第 FpWords 到 2*FpWords-1 limb）；汇编为 amd64 `SUBQ/SBBQ` 链加 `SBBQ $0` 物化借位掩码、`ANDQ` 素数后 `ADDQ/ADCQ` 写回高半段，arm64 `SUBS/SBCS` 链加 `SBC ZR, ZR, reg` 物化掩码、`AND` 素数后 `ADDS/ADCS/ADC` 写回高半段并以 `LDP/STP` 成对读写。常见于蒙哥马利形式素数域双倍宽乘积（2n limb 宽域值）的差值运算，输出继续供宽域约简消费。

## 1. x86 到 ARM64 的映射

1. 全宽主减链 `SUBQ/SBBQ` 对应 `SUBS/SBCS`，末 limb 的借位用 `SBC ZR, ZR, reg`（amd64 `SBBQ $0, reg`）物化为全 1 掩码；C 写法 `mask = 0 - borrow`（见 `atoms/isa-mapping.csv` S27、S33）。
2. 掩码化回补：素数常量逐 limb AND 掩码后走进位链相加（`kp_fp_add_masked_chain_u64`），基址是高半段起点 `z + n`；掩码为 0 时整链等于加 0，全程无分支。回补的最终进位按上游语义丢弃（见 S66 的 `ADDS` 与 S32 的进位链映射）。
3. 素数常量在汇编里以全局符号重定位（`·P503+16(SB)` 等）加载；通用实现改为调用方传入的只读 n-limb 数组，叶子热函数不再依赖全局符号与重定位（上游同族 rdc 曾因全局变量与 MULX 的编译器交互踩坑，教训同源）。
4. 稀疏模数（p 低若干 limb 相同或为 0）的汇编会复用同值寄存器；通用实现直接读素数数组，稀疏性优化留给按模数特化的档位。
5. ARM64 用 `LDP/STP` 成对读写并把借位运算与成对加载交错以隐藏串行链延迟；amd64 因寄存器压力把 16 limb 拆成两段处理，通用循环无需模仿。

## 2. 档位设计

- 仅保留 scalar 档并标记 `no_vectorize`：每个 limb 的写回依赖上一 limb 的借位或进位，SIMD 无法沿 64 位 lane 传播，向量化只会增加跨 lane 搬运。
- 固定位宽用宏生成薄包装（见 `optimizations/skeletons/fpfield-widesub-fixed/skeleton.h`），编译期常量 limb 数展开成直线链，形状与手写汇编一致。
- 上游演进通用做法：热路径去堆分配、调用方拥有缓冲并原地写 `z`；用单一构建标签（`purego`）门控汇编路径，防止汇编与纯 Go 回退漂移。

## 3. 边界与校验

- 宽域输入没有窄域半约简前提：`x`、`y` 是任意 2n-limb 无符号值（上游场景是小于 `p^2` 的双倍宽乘积，且 `p < 2^(64n)`），减法按 `2^(64*2n)` 回绕。
- 借位路径回补 `p * 2^(64n)`：回补量是 p 的倍数。在上游输入契约（`x, y < p * 2^(64n)`）下，回补后必然溢出一次到第 2n limb 之外的进位，丢弃该进位恰好抵消借位回绕，存储值精确等于非负整数 `x - y + p * 2^(64n)`，mod p 与 `x - y` 同余，可直接交给宽域约简消费。超出该契约的输入按回绕语义定义，差分 oracle 以纯 Go 回退为准（回绕 + 掩码回补 + 丢弃最终进位）。
- 本算子输出是宽域差值，严禁当成完整模归约结果使用；消费方必须再过宽域约简（兄弟算子）或自行归约。
- 宽度契约：`z`、`x`、`y` 为 2n limb、`p` 为 n limb 且恰好填满高半段；kernel 入口求有效宽度并对越界截断，越界 limb 不读不写；宽度为 0 或 1 时为空操作，不得越界访问。
- `z` 与 `x` 或 `y` 完全重叠（原地）合法：减链与回补链都逐 limb 先读后写；差分测试必须包含别名场景；`p` 数组只读。
- 必须覆盖：`x >= y`（无借位，高半段不变）、`x < y`（借位回补）、`x = 0` 且 `y` 全 1（全链借位）、回补在高半段内的进位涟漪与溢出丢弃。

## 4. 复用边界与背景教训

- 源家族服务一条基于超奇异同源的密钥封装协议，该协议已于 2022 年被公开密码分析攻破并从标准进程下线。本资产只沉淀双倍宽域减法加借位掩码回补这一层通用大数运算，供任何蒙哥马利形式素数域或一般双倍宽大数差值计算复用；不得用于重建原协议构造，也不要假设素数数组对应某个特定模数。
- 与兄弟算子的边界：窄域半约简模减法（`subP<位宽>`，n limb、借位在低位补 p）与双倍宽无修正加法（`adlP<位宽>`）是独立算子；本算子只覆盖 2n limb 宽域差值加 `p` 高半段移位回补。

## 5. 关联资产

- kernel：`optimizations/kernels/fpfield-widesub-p`（变长通用循环）。
- skeleton：`optimizations/skeletons/fpfield-widesub-fixed`（固定位宽宏包装）。
- primitives：`crypto_storage_ops.h` 的 `kp_fp_sub_chain_u64`、`kp_fp_borrow_mask_u64`、`kp_fp_add_masked_chain_u64`、`kp_fp_widesub_p_u64`。
- 兄弟算子：`fpfield-modadd-2p` / `fpfield-modadd-fixed`（窄域模加）、`fpfield-mul-wide` / `fpfield-mul-wide-fixed`（宽域乘）；adl 双倍宽无修正加法由 `bigint-add-fixedwidth` 覆盖（其 match_rules 已拥有 adlp 位宽拼写）；规划中的 `fpfield-modsub-p`（窄域模减）与 `fpfield-mont-reduce`（宽域约简）与本算子 match_rules 双向互斥。
