# Playbook: 素数域半约简模减的掩码化条件修正（`fpfield-modsub-2p`）

> 适用形态：函数名含 `subP<位宽>`（如 subp503、subp751），签名为三个定宽 limb 数组输出 `z = x - y` 模约简，纯 Go 回退是 `bits.Sub64` 主减链、借位扩成全 1 掩码、再按掩码加回倍模数；汇编为 `SUBQ/SBBQ` 或 `SUBS/SBCS/SBC` 链加掩码化 `ADDQ/ADCQ` 或 `ADDS/ADCS` 链。常见于蒙哥马利形式素数域（503/751 位等固定宽度）的外层加减法，与 `fpfield-modadd-2p` 互为加减镜像。

## 1. x86 到 ARM64 的映射

1. 主减链 `SUBQ/SBBQ` 对应 `SUBS/SBCS`，最后一个 limb 用 `SBC` 收尾并借出链尾借位（见 `atoms/isa-mapping.csv` S33、R01）；首 limb 必须用无借位输入的 `SUBQ/SUBS`，写成带借位形式会把未定义的进位输入传播进结果（R01）。
2. 借位转全 1 掩码有三种等价写法：amd64 先清零寄存器再 `SBBQ $0, reg`；arm64 `SBC ZR, ZR, reg`；C 写法 `mask = 0 - borrow`（R02）。掩码语义统一为“借位发生则全 1”。
3. 条件加回：倍模数常量逐 limb AND 掩码后走进位链相加，掩码为 0 时整链等于加 0，全程无分支（`kp_fp_add_masked_chain_u64`，R03）。掩码必须来自 R02 的全字扩展，不得用窄位宽选择值直接 AND。
4. 稀疏模数的汇编会复用字值相等的寄存器（倍模数多个 limb 相同或为 0）并用 `LDP` 成对装载；通用实现直接读倍模数常量数组，稀疏性优化留给按模数特化的档位（R04）。
5. ARM64 上用 `LDP/STP` 成对读写（一次 2 limb），并把配对加载与借位运算交错以隐藏串行链延迟。
6. 减法借位方向与加法进位相反：ARM 的 C=1 表示无借位，与 x86 CF 语义相反，链式转换条件见 S33，不得沿用加法链的判断方向。

## 2. 档位设计

- 仅保留 scalar 档并标记 `no_vectorize`：每个 limb 的写回依赖上一 limb 的借位，SIMD 无法沿 64 位 lane 传播借位，向量化只会增加跨 lane 搬运。
- 热路径去堆分配，调用方拥有缓冲并原地写 `z`；固定位宽用宏生成薄包装（见 `optimizations/skeletons/fpfield-modsub-fixed/skeleton.h`），编译器展开成直线借位链，形状与手写汇编一致。
- 920B 验收做 scalar 差分与保护页校验即可，不需要额外硬件特性档位。

## 3. 边界与校验

- 半约简前提：`0 <= x,y < 2p` 且 `4p <= 2^(64n)`（最高 limb 留至少 2 bit 余量），此时 `x-y >= -2p`，加回一次倍模数后必然落在 `[0, 2p)`，修正加回的进位输出恒为 0；紧到余量不足的模数不适用本原语，须按负例处理。
- `x >= y`（无借位路径，直接取差）与 `x < y`（借位路径，加回倍模数）都必须覆盖；`x = y` 结果为 0；`y = 2p-1`、`x = 0` 覆盖全链借位。
- `z` 与 `x` 或 `y` 完全重叠（原地）合法：每个 limb 先读后写；差分测试必须包含别名场景；倍模数数组只读。
- 输入未半约简属违约输入，差分 oracle 必须生成合法输入，违约输入行为不定义。
- 上游 git 历史中的通用教训：常量时间选择点必须掩码化（异常输入曾把全零中间值带进后续同源运算，修复方式是引入常量时间条件覆盖）；汇编热路径不得引用全局模数符号（编译器对全局符号重排有缺陷），应改为调用方传入常量数组；构建标签保持单一规范形式，避免汇编路径与纯 Go 回退漂移。

## 4. 复用边界与背景教训

- 源家族服务的是一条基于超奇异同源的密钥封装协议，该协议已于 2022 年被公开密码分析攻破并从标准进程下线。本资产只沉淀 n-limb 素数域半约简模减这一层通用域算术，供任何蒙哥马利形式素数域或一般大数模运算复用；不得用于重建原协议构造，也不要假设倍模数常量数组对应某个特定素数。
- 本算子只做“减后按借位加回 2p”的半约简；若需要把 `[0, 2p)` 收敛到 `[0, p)`，用 `fpfield-reduce-2p`（减 p 一次的最终约简）；若输入可能是双倍宽 FpX2 数组的宽减法，属于独立算子（见 manifest.json 的 merge_hints），不得用本算子劫持。

## 5. 关联资产

- kernel：`optimizations/kernels/fpfield-modsub-2p`（变长通用循环）。
- skeleton：`optimizations/skeletons/fpfield-modsub-fixed`（固定位宽宏包装）。
- primitives：`crypto_storage_ops.h` 的 `kp_fp_sub_chain_u64`、`kp_fp_borrow_mask_u64`、`kp_fp_add_masked_chain_u64`、`kp_fp_modsub_2p_u64`，以及镜像算子 `kp_fp_modadd_2p_u64`、`kp_fp_reduce_chain_u64`。
- 兄弟算子：`fpfield-modadd-2p`（模加，match_rules 双向互斥）、`fpfield-reduce-2p`（最终约简）、双倍宽 FpX2 宽减法（独立 kernel，见 manifest.json 的 merge_hints）。
