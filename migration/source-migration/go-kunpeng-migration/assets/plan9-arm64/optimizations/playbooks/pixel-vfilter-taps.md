# Playbook: 垂直多抽头重采样滤波（`pixel-vfilter-taps`）

> 适用形态：函数名含 `verticalNEON`/`verticalTaps`/`vFilter`/`vResample` 词干，签名为 int16 输出指针加 u8 源行指针、行距 stride、int16 权重表、抽头数 taps 与列块计数，语义为逐 16 像素列块的垂直滤波：`acc[k] = sum_t w[t] * src[t*stride + k]`（u8 加宽到 int32），`out[k] = sat_i16((acc + 0x200) >> 10)`，每块写 16 个 int16。

## 1. 定点契约与常数推导

| 项 | 值 | 含义 |
| --- | --- | --- |
| 移位量 | #10 | 10 位小数定点的权重尺度；舍入偏置为 2^9 = 0x200 |
| 权重 | int16 | 可为负；`w[t]` 经广播寄存器覆盖块内全部 16 lane |
| 累加器 | int32 | 上界 `taps * max|w| * 255`；taps 小于等于 64 且 `|w|` 小于等于约 1024 时 `|acc|` 不超过 2^24，int32 无溢出 |
| 块宽 | 16 像素 | 每 tap 读 16 字节源行，每块写 32 字节 int16 |
| stride | 行距 | 每 tap 的行偏移 `t * stride`，行内 16 列连续 |

舍入等价：`(acc + 0x200) >> 10` 的有符号算术右移与 `SQRSHRN #10` 的舍入位一致。饱和等价：`SQRSHRN` 饱和到 int16，而在上述累加器界内唯一可能触发的饱和就是移位后的 int16 边界，故显式 int16 clamp 逐值相等。权重或采样超出该界时须重推上界并补 int32 溢出防护，不得沿用本 kernel。

## 2. 档位设计

- scalar 档：逐块 16 元素 int32 累加循环，`(v + 0x200) >> 10` 后显式 clamp，标记 `no_vectorize`，作差分基准，返回 n。
- neon 档（默认）：每块清零 4 个 int32 累加器（`VEOR`），每 tap 一次 `VLD1` 16 字节、`VUXTL/VUXTL2` 无符号加宽到两半、一次权重广播，4 组 `SMLAL/SMLAL2` 覆盖列 0..15，`SQRSHRN/SQRSHRN2 #10` 收窄成两个 int16 向量，成对 `VST1` 写 32 字节；无尾部循环，n 即块数。
- 母本中 `smlal/smlal2`、`sqrshrn/sqrshrn2` 以 WORD 编码（plan9 命名表当时未覆盖），C 内联用 `vmlal_s16/vqrshrn_n_s32` 不受影响；手写汇编侧按 ARM ARM 编码并在门禁解码核对（`pixel-rgba-f64` 谱 L01 同类缺口先例）。
- 母本调度把全部 16 次装载放在算术之前（顺序核上装载与乘法不互锁），移植时可保留该次序但不必强求。

## 3. 校验方法

- 随机权重与随机源行对拍 neon 与 scalar，逐 int16 相等；权重覆盖正负两端。
- 饱和边界：`taps=64`、全部 `w=1024`、全部采样 255 时 `acc = 16711680`（2^24 之下），移位后 16320，不触饱和；改 `w=-1024` 时 `acc = -16711680`，移位后 -16319，验证负值路径；构造 `w=32767` 类越界权重仅在重推上界后进行。
- 结构边界：`taps=1`（单权重直通移位）、`stride=16`（紧排行）与 `stride` 不对齐 1 字节；保护页用例覆盖 `n=1` 与最后一行的第 16 字节。
- 返回值契约：两档都返回 n（块数），调用方据此核对写入 `16n` 个 int16。

## 4. 正反例

- Good Case：权重每 tap 广播一次（`VLD1R` 2 字节到 8 个 H lane），在 tap 循环内复用于全部 16 列；累加器每块清零后串行累加。
- Bad Case 1：把权重广播装载放进按列重复的内层（每列每 tap 重灌一次），权重流量放大 16 倍；正确位置是每 tap 一次、16 列共享。
- Bad Case 2：对累加器用无符号 `SQRSHRUN` 或无符号 `UQSHRUN`：权重可负则累加可负，无符号形式把负值错收为零；必须用有符号 `SQRSHRN`。

## 5. 复用边界与路由互斥

- 本算子收敛垂直方向的多抽头重采样（u8 到 int16 中间结果）。水平方向兄弟（`horizontal`/`hfilter` 词干）共享逐 tap 累加形态但方向与展开不同，列入本算子排除词，沉淀时各自成算子并互排。
- 色度转换族（`ycc`/`torgba` 词干）与像素格式展开族是近邻不同类：本算子排除 `torgba`/`ycc`，色度转换算子反向排除 `vfilter`/`hfilter`，双向互斥。
- 4 抽头特化（两输出共寄存器、乘法数减半）是本形态的展开变体，参数化不足时先归本算子，确有稳定第二形态再拆分并双向补排除词。

## 6. 关联资产

- kernel：`optimizations/kernels/pixel-vfilter-taps`（scalar + neon 两档，返回 n）。
- 指令映射：`atoms/isa-mapping.csv` N2（SMLAL/SMLAL2 广播乘累加）、N3（SQRSHRN 舍入饱和收窄）、N4（VLD1R 广播装载）、N5（VUXTL/VUXTL2 无符号加宽，父行 V20）。
- 同域近邻：`pixel-ycc2rgba-u8`（色度转换，词干互斥）、`vector-sadd-i16`（int16 饱和算术，不同算子类）。
