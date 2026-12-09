# Playbook: int16 有符号饱和逐元素加（`vector-sadd-i16`）

> 适用形态：函数名含 `sadd`/`satadd`/`addsat`/`saturatingAdd` 词干，签名为两个 `*int16` 加长度参数或两个 `[]int16` 切片，语义 `dst[i] = sat_s16(dst[i] + src[i])`，逐元素原地写回，处理长度取两缓冲较小者。常见于音频/电信 DSP 的样点混合与限幅叠加。amd64 向量主体用 SSE `PADDSW`，尾部用 32 位中间和加 CMOV 夹限；arm64 向量主体用基础 NEON 饱和加（plan9 命名表缺口经 `WORD` 原始编码落地），尾部用 `CMP`+`CSEL` 两步夹限。

## 1. x86 到 ARM64 的映射

1. 向量主体：amd64 `PADDSW X1, X0`（8 lane 有符号字饱和加）对应 arm64 `SQADD V1.H8, V1.H8, V0.H8`，逐 lane 语义完全等价（`atoms/isa-mapping.csv` T01）。plan9 arm64 命名表不提供饱和向量加助记符，汇编侧按 `WORD $0x4E600C21` 原始编码落地；C 内联直接用 `arm_neon.h` 的 `vqaddq_s16`，属基础 NEON，`armv8-a` 档无需任何特性宏。
2. 装载与存储：`MOVOU 0(BX), X0` 对应 `VLD1 (R1), [V0.H8]`，非对齐 16B 装载；源移植已核对通道数为 `.H8`（8 lane），`WORD` 编码的 Q 位与 size 位必须与通道数一致，错位会静默改变 lane 宽度。
3. 标量尾循环：amd64 `CMPL`+`CMOVLGE`+`CMOVLLT` 两步夹限对应 arm64 `CMP`+`CSEL GT`+`CSEL LT`（T02）。plan9 arm64 的 `CMP Rn, Rm` 按 `Rm - Rn` 置条件码，`CSEL 条件, src1, src2, dst` 条件成立取 src1；两步夹限之间不得插入写 NZCV 的指令。
4. 中间和宽度：夹限前必须先加宽到 32 位（`MOVLWLSX`/`MOVH` 符号扩展后 32 位相加）；直接做 16 位加会先溢出再夹限，越界值被错误回绕。
5. 短循环占比高时，编译器生成的标量代码可能与汇编相当；档位取舍以 ARM64 真机 ABBA 实测为准，不按指令条数推断。

## 2. 档位设计

- scalar 档：普通 32 位中间和加分支夹限循环，标记 `no_vectorize`，保证逐元素语义的差分基准稳定。
- neon 档（默认）：`vqaddq_s16` 每次 8 lane，双寄存器展开主体 + 单寄存器收尾 + 标量尾循环；饱和语义由指令本身完成，向量主体不再出现比较夹限。
- 不设 sve 档：非预测化 `SQADD` 向量形式属 SVE2，目标真机（SVE1 档）不可用；用 `svadd`+`svmin`/`svmax` 预测化仿真饱和增加每 lane 两条额外指令，无实测收益证据。若未来补 sve 档，必须先在 `armv8-a` 与 920B 完整 ISA 两档下 0 报错编译并经 ABBA 裁决后才可入档。
- 两档均只依赖 `<stdint.h>`（neon 另加 `<arm_neon.h>`），freestanding C99，无 libc 依赖。

## 3. 边界与校验

- 长度契约：`n = min(len(dst), len(src))`，`n = 0` 不写任何内存；只写前 n 个元素，尾部越界元素保持原值。
- 别名契约：`dst` 与 `src` 精确重合（`dst == src`，相当于逐元素 `sat_s16(2x)`）或完全不重叠时结果确定；部分重叠不在契约内，差分与保护页测试只覆盖前两种。
- 饱和边界：`32767 + 1 → 32767`、`-32768 + -1 → -32768`、`-1 + 1 → 0`、全负操作数、无饱和直通各需覆盖；`dst == src` 的双饱和（`32767 + 32767 → 32767`）单独成例。
- 差分 oracle：纯 Go 逐元素 `int32` 中间和加 if 夹限即可作参考实现，无需查表。
- 保护页敏感：两缓冲独立分配，最后一元素恰在页尾时 neon 档不得越过 `n` 读写。

## 4. 复用边界与路由互斥

- 本算子只收敛 16 位有符号饱和加。无符号饱和加（`uadd`/`uqadd`/`usatadd` 词干）、饱和减（`subsat`/`satsub`/`ssub` 词干）语义互斥，属未来兄弟算子，双方路由需双向补齐排除词后另行沉淀。
- 词干 `sadd` 是尾缀复数业务名的子串（`itemsAdd`、`rowsAdd`、`namesAdd` 等小写连写后含 `sadd`），且 `saddle` 是真实英文词；排除表已覆盖常见形态，负向样本须固定 `SaddlePoint`、`ItemsAdd`、`RowsAdd` 零误报。
- 与浮点向量加（`vaddf32`/`vaddf64`）、向量乘常数（`addconst`/`axpy`）、模加（`modadd`）词干互斥；无魔数常量可用，路由完全依赖词干精确度（priority 110）。
- 源家族 git 教训泛化：同文件族的标量变换函数曾改回编译器生成代码并实测更快，说明短循环汇编收益有限；以及 ARM64 直译移植时因命名表缺口改用原始编码，迁移后必须核对编码的通道数与符号性，不得照抄十六进制而不解码。

## 5. 关联资产

- kernel：`optimizations/kernels/vector-sadd-i16`（scalar + neon 两档，切片按 `(ptr, len)` 双槽展开，入口内求 n）。
- primitives：`atoms/primitives/numeric_ops.h` 的 `kp_vsadd_i16_scalar`、`kp_vsadd_i16_neon`（本簇新增，供其他 kernel 或 Go 侧骨架内联复用）。
- 指令映射：`atoms/isa-mapping.csv` T01（`PADDSW` 到 `SQADD .H8`，父行 V16 的 16 位一对一细化）、T02（CMOV 夹限对到 CSEL 夹限对）。
- 同域近邻：`vector-add-f32`/`vector-add-f64`（无饱和浮点加）、`prefix-sum-u32`（前缀和）；词干互不相交，无抢占。
