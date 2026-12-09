# mlkem-ntt-mulacc

## 适用场景
Go 项目迁移到鲲鹏后需要 ML-KEM（FIPS 203）NTT 域逐点乘法时使用本内核。
典型位置：K-PKE 加密（密文分量累加）、解密（噪声消去前的中间量）、
密钥生成（公钥 t = A·s + e 累加）。源实现以 internalNTTMulAccBaseNEON /
internalNTTMulBaseNEON / internalNTTMulAccKeyGenBaseNEON 三个入口成对出现，
Base 变体面向无 FEAT_RDM 的 ARMv8.0 核，语义与 RDM 变体一致。

## 语义
NTT 域元素按二次多项式成对组织：系数 (f[2i], f[2i+1]) 是模 x^2 - zeta 的
余式的两个系数，zeta 由 γ 表第 i 项承载。逐点乘法按对计算：
偶位 out[2i] = MontMul(a0,b0) + MontMul(MontMul(a1,b1), γ_mont[i])
奇位 out[2i+1] = MontMul(a0,b1) + MontMul(a1,b0)。
每个乘积带一次 R^-1 因子，γ_mont 已预乘 R 抵消偶位链上多出的一次，
因此对结果 delta 是真积的 Montgomery 表示（R^-1 缩放），取值 [0, q)。
accumulate 形式：acc[i] = fieldAdd(acc[i], delta[i])，acc 保持 Montgomery 域。
keygen 形式：delta 先经 MontMul(delta, rr) 转回标准域再累加。密钥生成累加器
初值是误差多项式 e 的 NTT 像（标准域），公钥 t 直接字节编码，因此每次累加
的 delta 必须去掉 R^-1 因子；MontMul(delta, rr) = delta·R^2·R^-1 = delta·R^-1·R^0，
恰好完成转换。两种 accumulate 不可互换：普通 mulacc 混入 rr 会使密文整体
偏离一个 R 因子；keygen 漏掉 rr 会让公钥字节编码错误且测试向量直接失败。

## 常量表
| 名称 | 值 | 含义 |
| --- | --- | --- |
| q | 3329 | 模数 |
| R | 2^16 | Montgomery 半径 |
| r | 2285 | R mod q，Mont(1) |
| qNegInv | 3327 | -q^-1 mod 2^16 |
| rr | 1353 | R^2 mod q，keygen 域转换系数 |
| gammasMontgomery[128] | 见 scalar.c | γ[i]·R mod q，二次对常数 |
MontMul(a,b)：t = low16(a·b)·qNegInv（uint16 回绕），v = (a·b + t·q) >> 16，
v >= q 时减 q。qNegInv 与 R 绑定：R=2^16 配 3327，不得用 ML-DSA 的
R=2^32 与 4236238847 代替，两套常量混用是静默的域错误。
源 asm 的 γ 表按 [Mont(1), γ_mont[0], Mont(1), γ_mont[1], ...] 交错布局
（8×int16 一轮 4 对），偶位乘 Mont(1) 等价于不乘；标量层直接用 128 项
gammasMontgomery 表即可，语义一致。

## NEON 参考路径（记录用，非编译要求）
8×int16 一轮：VLD1.P 后进装载 lhs/rhs/γ 表；VREV32 .H8 交换 rhs 相邻
半字得到交叉项操作数；MUL 取 16 位低积、SQRDMULH 取折算高位积配合
qNegInv 完成 lane 内 Montgomery 乘（hi' = Round(2·hi)，VSSHR #1 折半，
VSSHR #15 取符号位加回修正）；VADDP 同源成对求和得偶位和与交叉和；
CMGT.U + VAND + VSUB 做一次 <q 条件减；VZIP1 把偶/奇两半按
[e0,o0,e1,o1,...] 重交错回自然序；普通 mulacc 读 acc、VADD 后再做一次
条件减；keygen 变体在累加前多一次 MontMul(delta, rr 广播向量)。
FEAT_RDM 核上 SQRDMULH+VADD 展开可换成 SQRDMLAH 单指令。

## 移植步骤（amd64 → arm64）
1. x86 侧同语义入口走 AVX2 聚合变体，arm64 侧按上节 lane 结构重写；
   标量层按 scalar.c 的对结构实现，无数据分支，常量时间。
2. canonical n = 256（每元素 256 系数、128 对）；内核按 n 参数泛化，
   n 必须为偶数，负 n 视为调用方错误按 no-op 处理。
3. acc/out 各项调用前须已在 [0, q)；内核对每次求和做且只做一次
   条件减，输出全约减。
4. 矩阵行遍历等上层循环按 8 系数一轮调度 NEON 路径，尾部用标量对
   结构兜底；γ 表索引随对序号 i/2 前进，不得随系数序号线性递增。

## 验证
1. 差分：把纯 Go Montgomery 参考实现（fieldMontReduce/fieldMontMul/
   nttMontMul 语义）移植进宿主机测试，确定性伪随机输入填满 [0,q)，
   三入口全数组比对。
2. 一致性：mulacc 以 acc 清零调用，结果应等于 out-of-place mul 输出。
3. keygen 性质：mulacckg 以 acc 清零调用，结果应等于
   MontMul(mul 输出, 1353) 逐项成立；再叠一层 acc 累加语义比对。
4. 边界：输入取 0 与 q-1 的边界 lane、n=2 最小对、γ 索引首尾对齐。

## Good Case / Bad Case
Good Case：按对组织系数，偶位乘 γ_mont[i/2]，keygen 变体累加前先
MontMul(delta, 1353)，每次求和一次条件减，全部输出落在 [0, q)。
Bad Case：把 3329/3327 常量带进 ML-DSA 代码（或反向）。两套方案的
Montgomery 半径与 qNegInv 不同，常数用错后输出仍在某个 [0, q') 区间内、
结构检查全部通过，只有标准测试向量或跨方案差分能暴露；同理，把
keygen 变体当普通 mulacc 用（漏 rr 转换）会让公钥编码整体错一个
R^-1 因子。
