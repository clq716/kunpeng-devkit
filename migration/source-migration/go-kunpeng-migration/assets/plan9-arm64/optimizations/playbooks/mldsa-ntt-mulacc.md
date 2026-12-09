# mldsa-ntt-mulacc

## 适用场景
Go 项目迁移到鲲鹏后需要 ML-DSA（FIPS 204）NTT 域逐点乘法时使用本内核。
典型位置：签名验证中 cNTT 与多项式向量的逐点乘、承诺 w = A·y 的
矩阵行乘向量点积、私钥缓存多项式与挑战多项式的逐点乘。源实现以
nttMulBaseNEON / nttMulAccBaseNEON / nttMatRowVecMulBaseNEON 三个入口
出现，Base 变体面向无 FEAT_RDM 的 ARMv8.0 核，语义与 RDM 变体一致。

## 语义
与 ML-KEM 不同，ML-DSA 的 NTT 覆盖完整 256 维环，逐点乘法按独立
lane 计算，没有 γ 配对与二次多项式结构：
out[i] = MontMul(lhs[i], rhs[i])，i 遍历 0..255。
accumulate 形式：out[i] = fieldAdd(out[i], MontMul(lhs[i], rhs[i]))，
out 是累加器，调用前各元素须已在 [0, q)。
矩阵行乘向量：对每个系数位置 i，dst[i] = Σ_j MontMul(vec[j][i],
matRow[j][i])，每个部分和做一次条件减；vec 与 matRow 是 len 个连续的
256 系数元素（元素步长 1024 字节），点积沿多项式方向累加、按系数位置
对齐。dst 是覆写语义：先算完整点积再赋值，不叠加 dst 原值。
参数集对应的 canonical len 为 4、5、7；len=1 时跳过累加直接存首个乘积。

## 常量表
| 名称 | 值 | 含义 |
| --- | --- | --- |
| q | 8380417 | 模数 |
| R | 2^32 | Montgomery 半径 |
| r | 4193792 | R mod q，Mont(1) |
| qNegInv | 4236238847 | -q^-1 mod 2^32 |
MontMul(a,b)：t = low32(a·b)·qNegInv（uint32 回绕），v = (a·b + t·q)>>32，
v >= q 时减 q。qNegInv 与 R 绑定：R=2^32 配 4236238847，不得用 ML-KEM
的 R=2^16 与 3327 代替，两套常量混用是静默的域错误。本内核不需要
zeta 或 γ 常量表，NTT 变换层才消费那些表；广播的 q 与 qNegInv 是
唯一常量。

## NEON 参考路径（记录用，非编译要求）
一轮 8×int32：VLD1.P (32) 双寄存器成组装载 lhs/rhs；lane 内 Montgomery
乘用 MUL 取 32 位低积、SQRDMULH 取折算高位积（hi' = Round(2·hi)）配合
qNegInv 与 q 完成，VSSHR #1 折半、VSSHR #31 取符号位、VAND q、VADD
加回修正，输出 [0, q)；逐点乘一轮处理 32 字节两组、循环 32 轮覆盖
256 系数；accumulate 形式装载 out 后 VADD，再做一次 CMGT.U + VAND +
VSUB 条件减；矩阵行乘向量外层按 32 字节 chunk 遍历系数、内层沿
len 个元素以 1024 字节步长累加，每个部分和立即条件减。FEAT_RDM 核上
SQRDMULH+VADD 展开可换成 SQRDMLAH 单指令。

## 移植步骤（amd64 → arm64）
1. x86 侧同语义入口走 AVX2 聚合变体，arm64 侧按上节 lane 结构重写；
   标量层按 scalar.c 逐 lane 实现，无数据分支，常量时间。
2. 逐点入口 canonical n = 256；矩阵行乘向量的 n 参数是整元素个数
   （canonical 4/5/7），元素内系数个数固定 256。Go/asm 参数序是
   (lhs, rhs, out) 且累加器在最后，C 层把目的放首参，回接 asm 时须
   调换指针。
3. out 各项调用前须已在 [0, q)；每次求和做且只做一次条件减。
4. dst 与 vec/matRow 不得重叠；dst 每个系数只写一次，覆写语义。

## 验证
1. 差分：把纯 Go 参考（fieldReduce/fieldMul/fieldAdd 与三个 Generic
   函数语义）移植进宿主机测试，确定性伪随机输入填满 [0,q)，三入口
   全数组比对，矩阵行乘向量覆盖 len = 1、2、4、5、7、8。
2. 一致性：mulacc 以 acc 清零调用，结果应等于 out-of-place mul 输出。
3. 覆写检查：dst 预填哨兵值后调用矩阵行乘向量，全部 256 项必须被
   替换且与参考一致，证明不是累加语义。
4. 边界：输入取 0 与 q-1 的边界 lane、n=1 最小长度、首个乘积短路。

## Good Case / Bad Case
Good Case：逐 lane 独立 MontMul，累加入口每次更新一次条件减；矩阵行
乘向量按系数位置对齐、沿 len 个元素累加，先算完再整体覆写 dst。
Bad Case：把 8380417/4236238847 常量带进 ML-KEM 代码（或反向）。两套
方案的 Montgomery 半径与 qNegInv 不同，常数用错后输出仍在某个
[0, q') 区间内、结构检查全部通过，只有标准测试向量或跨方案差分能
暴露；同理，给矩阵行乘向量加 dst 累加语义会保留旧值，签名验证结果
整体错位且 len=1 的短测试可能碰巧通过。
