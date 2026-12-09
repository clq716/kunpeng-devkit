# Playbook: 整数逐元素回绕加（`vector-add-int`）

> 适用形态：函数名含 `addI16`/`addU32`/`polyAdd` 词干，签名为三个同宽缓冲（`*int16`/`*uint32`/切片各带长度），语义 `dst[i] = a[i] + b[i]` 逐 lane 二补数回绕，处理长度取三者最小。典型场景是格密码多项式逐元素加（ML-KEM 类的 i16 系数、ML-DSA 类的 u32 系数）与任何定宽整数向量混合。本算子把 i16 与 u32 两个母本宽度合并为 1 个按 `elemBits` 参数化的 kernel（同族 10% 差异 `param_only` 合并规则）。

## 1. x86 到 ARM64 的映射

1. 向量主体：amd64 `VPADDW Y1, Y0, Y1`（i16）/`VPADDD`（u32）对应 arm64 `VADD V1.H8, V1.H8, V0.H8` / `VADD V1.S4, V0.S4, V0.S4`，逐 lane 回绕语义完全等价（既有行 V10/V11，本簇无新行）。回绕加不需要饱和指令，普通 `VADD` 即可。
2. 定宽展开：i16 每 q 寄存器 8 lane、u32 每 q 寄存器 4 lane；双寄存器展开主体 + 单寄存器收尾 + 标量尾循环，与 `vector-sadd-i16` 同构。
3. 标量尾循环：amd64 `ADDQ/ADDL` 对应 arm64 `ADD R1, R0, R0`（既有行 S25，无 flags 消费）；回绕语义下不需要 S66 的 `ADDS` 形式。
4. 符号性无关：定宽二补数回绕加的位级结果与符号解释无关，i16 用有符号或无符号加法指令结果一致；C 侧统一用无类型宽度运算（`(uint16_t)x + (uint16_t)y` 后截断）避免有符号溢出 UB。

## 2. 档位设计

- scalar 档：普通逐 lane 回绕加循环，标记 `no_vectorize`，差分基准。注意源家族 git 教训：同族标量变换曾改回编译器生成代码并实测更快，短循环档位取舍必须以 920B ABBA 实测为准，不按指令条数推断；Go 编译器对标量整数加循环的自动向量化质量很高，本算子的汇编收益预期主要在 256 元素级定长 poly 的展开排布。
- neon 档（默认）：`vaddq_s16`/`vaddq_u32` 主体 + 标量尾循环；接口按字节缓冲加 `elemBits`（16/32）参数化，两个宽度共享同一入口。
- 不设 sve 档：`whilelt` 预测化对纯回绕加无收益证据；补档须双档编译干净并经 920B ABBA 裁决。
- 两档只依赖 `<stdint.h>`（neon 另加 `<arm_neon.h>`），freestanding C99，全基础 NEON 无需特性宏。

## 3. 边界与校验

- 长度契约：`n = min(len(dst), len(a), len(b)) / (elemBits/8)`，`n = 0` 不写；只写前 n 个 lane。
- 对齐契约：三个缓冲在偏移 0 处须保持 `elemBits` 对应的元素对齐（Go 有类型切片天然保证）；字节子切片偏移必须保持元素对齐倍数，否则不在契约内。
- 别名契约：`dst` 与 `a` 或 `b` 精确重合（自加语义 `2x`）或完全不重叠时结果确定；部分重叠不在契约内。
- 回绕边界：`32767 + 1 → -32768`（i16）、`4294967295 + 1 → 0`（u32）、全负/全满值操作数、`dst == a` 自加各需覆盖；非法 `elemBits`（非 16/32）不写任何内存。
- 差分 oracle：纯 Go 逐 lane 加法即可，无查表无舍入。

## 4. 复用边界与路由互斥

- 本算子只收敛定宽回绕加。饱和加归 `vector-sadd-i16`（排除 `sadd`/`satadd`/`vsadd`/`sqadd`/`vqadd`），模加归 `fpfield-modadd-*`（排除 `modadd`），进位传播加归 `bigint-add-carry`（排除 `addcarry`/`addvv`/`wideadd`），乘累加归 `bigint-addmul-*`（排除 `addmul`）。
- 浮点向量加归 `vector-add-f32`/`vector-add-f64`（排除 `addf32`/`addf64`/`addfloat`），向量加常数归 `vector-add-const-f64`（排除 `addconst`/`axpy`），u64 逐 lane 加归 `u64-add-lane`，元素和归 `u64-sum`（排除 `addu64`/`sumu64`）。
- `add` 单词干过宽（会命中 `OrderItems` 类业务名），路由完全依赖双词复合词干（`addi16`/`i16add`/`polyadd` 等）加排除表（`interval`/`saddle`/`ladder` 等子串危险词），禁用裸 `add` 词干。
- 负向样本必须固定 `AddInterval`、`PrintAdd`、`OrderItems`、`SaddlePoint` 零误报；正负样本路由回归不得改变 `AddF64`、`Sadd`、`ModAdd`、`AddU64` 等既有算子命中。

## 5. 关联资产

- kernel：`optimizations/kernels/vector-add-int`（scalar + neon 两档，三切片按 `(ptr, len)` 展开加 `elemBits` 标量参数，入口内求 n）。
- primitives：无新增；基础 NEON `VADD` 直接内联。
- 指令映射：无新行；复用既有 S25（标量 ADDQ→ADD）、V10/V11（PADDB/PADDW/PADDL/PADDQ→VADD .B16/.H8/.S4/.D2）。
- 同域近邻：`vector-sadd-i16`（饱和 i16 加，词干互斥）、`vector-add-f32/f64`（浮点加）、`u64-add-lane`（64 位 lane 加）。
