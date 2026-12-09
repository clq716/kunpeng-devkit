# Playbook: int16 Barrett 约减（`barrett-reduce-i16`）

> 适用形态：函数名含 `barrettReduce`/`barrettMod` 词干，签名为 `p []int16` 加常数参数，语义对每个元素求 `t = floor(v*m / 2^(16+k))`（有符号高位乘加算术右移）后写回 `p[i] = v - t*q`。常用于格密码域乘之后的系数归域（canonical ML-KEM 类三元组 q=3329、m=20159=0x4EBF、k=10）。与 Montgomery 约减是不同算法，互为兄弟而非同义。

## 1. x86 到 ARM64 的映射

1. 商的高位乘：amd64 `VPMULHW V8, Y0, Y4` 取 v×m 有符号 16×16 乘积的高 16 位（即隐含 floor(v*m/2^16)），arm64 用 `SMULL` 把 lane 加宽到 32 位保存全宽乘积，后续补移位 `16+k` 等价（总移位 = 16+k，k 为 VPMULHW 隐含右移的补偿量）（`atoms/isa-mapping.csv` Z01，父行 V17）。
2. 算术右移：amd64 `VPSRAW $0x0a` 逐 lane 算术右移；arm64 对应 `SSHR`。必须用算术移位保 floor 语义：`VUSHR` 零填充会使负 lane 的商偏大 1，导致余数为负（`[0,q)` 契约被破坏）。VPMULHW 与 VPSRAW 都是 floor 语义，可直接对应。
3. 余数回减：amd64 `VPMULLW`（商×q 低 16 位）加 `VPSUBW`；arm64 收窄商到 16 位（`SQXTN`，商绝对值很小无饱和）后用整数 `MLS` 一次完成 `v - t*q`。C 内联为 `vmull_s16/vmull_high_s16 + vshlq_s32(v, vdupq_n_s32(-(16+k))) + vqmovn_s32 + vmlsq_s16`：移位量 k 是运行参数，NEON 移位立即数形式要求编译期常量，SSHL 负计数执行与 SSHR 完全同义的逐 lane 算术右移，全基础 NEON。
4. 命名表缺口：plan9 命名表仅有标量 `SMULL Xd, Xn, Xm`，向量 SMULL、SSHR、SQXTN、整数 MLS 均无命名形式，手写汇编向量主体须按 A64 编码以 WORD 落地并在门禁解码核对（sadd 批 T01 同类缺口先例）；C 内联与 c2plan9 编译不受影响。
5. 常数广播：amd64 `VPBROADCASTW` 两个魔数（m 与 q）入寄存器；arm64 `VDUP Rk, Vn.H8` 或 `MOVD` 加 `VPBROADCASTW` 等价，常数在入口物化一次。

## 2. 档位设计

- scalar 档：`(v*m) >> (16+k)` 加乘减回写循环，标记 `no_vectorize`，差分基准；同时是常数三元组正确性的最直读参照。
- neon 档（默认）：每迭代 8 lane，SMULL 全宽乘积 + SSHR + 收窄 + MLS，主体 + 标量尾循环；入口先做参数守卫。
- 不设 sve 档：预测化 `SMULL`/移位对 256 元素定长 poly 无收益证据；补档须双档编译干净并经 920B ABBA 裁决。
- 两档只依赖 `<stdint.h>`（neon 另加 `<arm_neon.h>`），freestanding C99，常数时间（无分支依赖数据，仅入口参数守卫）。

## 3. 边界与校验

- 参数契约：`0 < q <= 32767`、`m ∈ [-32768, 32767]`、`k ∈ [0, 15]`；非法参数整段不写，p 保持原值（fail-safe）。
- 常数契约：三元组必须在调用方值域上满足 `floor(v*m / 2^(16+k)) = floor(v/q)`；canonical (3329, 20159, 10) 下所有 `v >= 0` 的结果恒在 `[0, q)`，`v < 0` 的非负倍数同样落回 `[0, q)`，但 q 的负整数倍按母本 asm 的无舍入 floor 语义映射为 q 本身（不是 0）；换模数时必须重新推导 m 与 k，不得沿用 20159。
- floor 边界：`v = -1 → r = q-1`、`v = q → 0`、`v = -q → r = q`（无舍入 floor 语义的固定行为，负整数倍不归零）、`v = INT16_MIN → 522`（canonical）、`v = INT16_MAX → 2806`（canonical）各需覆盖；负输入依赖算术右移 floor，是本算子最高错误率环节，禁止为迁就负整数倍而补舍入偏置（会偏离母本 asm 逐位结果）。
- 差分 oracle：纯 Go `t := (int32(v) * m) >> (16 + k); p[i] = int16(int32(v) - t*q)` 即可；两档与 oracle 三方逐位一致。
- 保护页敏感：原地读写 `p[0:plen]`，NEON 主体 8 lane 块推进，尾循环逐元素，不得越界。

## 4. 复用边界与路由互斥

- 本算子收敛 i16 Barrett 约减。Montgomery 约减归 `fpfield-mont-reduce`（本算子排除 `montreduce`/`montgomery`/`redc`/`rdc`，词干天然不相交，无需回改对方）。
- 模加/模减、条件选择与交换、拒绝采样是互斥兄弟（排除 `modadd`/`modsub`/`cmov`/`cswap`/`rej`）；`rej-sample-12bit` 已声明魔数 3329/0xd01，本算子因此只声明乘数 20159/0x4ebf 作魔数，不声明 3329，避免与其路由重叠。
- 32 位/64 位 Barrett（如 32 位模数的域归约）是参数宽度不同的未来兄弟算子，沉淀时须与本算子双向补齐排除词，不得复用本算子词干。
- 路由优先级 120，靠 `barrettreduce` 精确词干加乘数魔数双信号；负向样本固定 `montReduce`、`rejUniform` 零命中本算子。

## 5. 关联资产

- kernel：`optimizations/kernels/barrett-reduce-i16`（scalar + neon 两档，切片 `(ptr, len)` 加三常数参数展开）。
- primitives：`atoms/primitives/crypto_storage_ops.h` 的 `kp_barrett_reduce_i16_scalar`、`kp_barrett_reduce_i16_neon`（本簇新增，供后续 fp2/fp kernel 与 Go 侧骨架内联复用）。
- 指令映射：`atoms/isa-mapping.csv` Z01（VPMULHW 四连序列到 SMULL+SSHR+SQXTN+MLS，含 floor 移位与命名表缺口说明，父行 V17）。
- 同域近邻：`fpfield-mont-reduce`（Montgomery，算法互斥）、`rej-sample-12bit`（同包拒绝采样，魔数互斥）、`vector-add-int`（同包逐元素加）。
