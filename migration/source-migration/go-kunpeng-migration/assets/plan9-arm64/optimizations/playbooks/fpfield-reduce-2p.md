# Playbook: 素数域半约简元素的条件减法最终归约（`fpfield-reduce-2p`）

> 适用形态：函数名含 `modP<位宽>`（如 modp503、modp751），签名为单输入 n limb 数组原地归约 `x = x mod p`，输入半约简 `0 <= x < 2p`，输出 `0 <= x < p`；纯 Go 回退是 `bits.Sub64` 减模数链、`mask := uint64(0 - borrow)`、再按掩码把模数加回；汇编为 `SUBQ/SBBQ` 或 `SUBS/SBCS/SBC` 链尾接掩码化条件加回。常见于蒙哥马利乘法或宽约减（rdc）之后的全域归一步骤。

## 1. x86 到 ARM64 的映射

1. 条件减法链首 limb 必须用无借位减：amd64 `SUBQ`、arm64 `SUBS`；写成 SBBQ/SBC 带借位形式会把未定义进位输入传播进结果（见 `atoms/isa-mapping.csv` R01）。
2. 借位转全 1 掩码有三种等价写法：amd64 `SBBQ $0, reg`；arm64 `SBC ZR, ZR, reg`；C 写法 `mask = 0 - borrow`（见 R02，加法侧孪生见 W03）。掩码语义统一为“借位发生则全 1”。
3. 条件加回：模数常量逐 limb AND 掩码后走进位链相加，掩码为 0 时整链等于加 0，全程无分支（见 R03，`kp_fp_add_masked_chain_u64`）。
4. 稀疏模数的汇编会复用字值相等的寄存器并用 16B 对齐 LDP 成对装载常量；通用实现直接读模数常量数组，稀疏位形优化只允许出现在按模数特化的档位，不得写进通用循环（见 R04）。
5. 与模加共用 S25/S27/S32/S33/S66 的减法链转换条件：SBB 与 SBC 借位方向相反，不能沿用加法进位方向假设。
6. ARM64 上用 `LDP/STP` 成对读写（一次 2 limb），并把配对加载与借位运算交错以隐藏链延迟。

## 2. 档位设计

- 仅保留 scalar 档并标记 `no_vectorize`：每个 limb 的写回依赖上一 limb 的借位或进位，SIMD 无法沿 64 位 lane 传播借位，向量化只会增加跨 lane 搬运。
- 上游演进沉淀两条通用做法：热路径去堆分配，调用方拥有缓冲并原地写 `x`（上游协议级基准曾降约 9% 耗时）；固定位宽用宏生成薄包装（见 `optimizations/skeletons/fpfield-reduce-fixed/skeleton.h`），编译器展开成直线链，形状与手写汇编一致。
- 920B 验收做 scalar 差分与保护页校验即可，不需要额外硬件特性档位。

## 3. 边界与校验

- 半约简前提：`0 <= x < 2p` 且 `2p <= 2^(64n)`（模数最高位下留 1 bit 余量）；输入超出 `[0, 2p)` 属违约输入，行为不定义，差分 oracle 必须生成合法输入。
- 双路径全覆盖：`x < p`（恒等路径，直接返回）与 `p <= x < 2p`（减法路径）；`x = p` 归约为 0；`x = 2p-1` 归约为 `p-1`；重复应用幂等，结果始终停在 `[0, p)`。
- 更新严格原地：`x` 既是源又是目的，差分测试必须包含别名场景；模数数组只读，任何实现不得写 `p`。
- 稀疏模数（低段 limb 为 0 或字值相等）在通用循环里按数组逐 limb 读取即可正确处理；特化档位复用寄存器的做法必须与位形绑定，不得上浮为通用假设。
- 秘密相关选择必须走常量时间掩码：上游曾在异常输入（全 0 代表元）上经寄存器扩散全零值形成侧信道，修复方式是引入常量时间条件覆盖，教训通用化为“归约路径不得出现数据相关分支”。

## 4. 复用边界与背景教训

- 源家族服务的是一条基于超奇异同源的密钥封装协议，该协议已于 2022 年被公开密码分析攻破并从标准进程下线。本资产只沉淀 n-limb 素数域条件减法最终归约这一层通用域算术，供任何蒙哥马利形式素数域或一般大数模运算复用；不得用于重建原协议构造，也不要假设模数常量数组对应某个特定素数。
- 本算子只覆盖 2n→1n 宽度不变的最终归约；2n→n 的蒙哥马利宽约减（rdc 形态，`z R^{-1} mod p`）是独立算子，归 mul/rdc 兄弟簇，二者不得互相抢占路由。宽约减输出半约简 `[0, 2p)`，再由本算子收尾，属顺序组合而非替代。
- 手写宽乘序列引用全局常量符号曾触发上游编译器缺陷（函数内全局引用与指令选择冲突）；通用实现把模数做成调用方持有的只读数组，规避该类问题。

## 5. 关联资产

- kernel：`optimizations/kernels/fpfield-reduce-2p`（变长通用循环）。
- skeleton：`optimizations/skeletons/fpfield-reduce-fixed`（固定位宽宏包装）。
- primitives：`crypto_storage_ops.h` 的 `kp_fp_reduce_chain_u64`（新增）与既有 `kp_fp_sub_chain_u64`、`kp_fp_borrow_mask_u64`、`kp_fp_add_masked_chain_u64`、`kp_fp_modadd_2p_u64`、`kp_fp_cmov_u64`。
- 兄弟算子：`fpfield-modadd-2p` / `fpfield-modadd-fixed`（模加）、宽乘归约簇（mul/rdc）、`fpfield-cswap`（条件交换与覆盖）；各簇 match_rules 对 addp/mulp/rdcp/cmovp/cswapp/modp 词干双向互斥（见 manifest.json 的 merge_hints）。
