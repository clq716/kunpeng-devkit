# Playbook: 8 抽头定点水平重采样（`pixel-hfilter8-taps`）

> 适用形态：函数名含 `horizontal`/`hfilter`/`resample` 词干（如 `horizontalNEON`、`horizontal4tapsNEON`），签名为 `func ...(out *byte, mid *int16, start *int32, w *int16, n int)` 或等价切片形式。语义：`out[k] = clamp_u8(round_right_shift_16(Σ_t w[k*8+t] * mid[start[k]+t]))`，int16 样点与 int16 权重加宽成 32 位逐 lane 积，成对相加归约后加 0x8000 算术右移 16 位，夹限到 0..255。常见于 picscale 风格重采样器的水平滤波段。

## 1. 移植要点

1. 加宽乘加：每输出 8 个 tap，逐 lane 用 `SMULL Vd.4S, Vn.4H, Vm.4H` 加 `SMLAL2 Vd.4S, Vn.8H, Vm.8H` 把 int16×int16 展开成 4 lane int32 积并累加；plan9 arm64 命名表缺这两条助记符，汇编侧按 `WORD` 原始编码落地（如 `0x0E68C010` 型 SMULL、`0x4E688010` 型 SMLAL2），解码时核对 Q 位与符号位。C 内联直接用 `arm_neon.h` 的 `vmull_s16` 加 `vmlal_high_s16`，属基础 NEON，`armv8-a` 档无需特性宏。
2. 归约树：8 个累加寄存器用 `VADDP`（C 内联 `vpaddq_s32`）两级成对相加，先配对得 4 个，再合成 2 个 4 lane 和寄存器，lane 布局恰好是 8 个输出各自的总和；任何一级配对错位都会把两个输出的部分和串到同一 lane，只能靠差分测试发现。
3. 舍入饱和移位：`SQRSHRUN Vd.8H, Vn.4S, #16`（含 `_2` 高半变体）把有符号 32 位 lane 舍入右移 16 位后无符号饱和收窄到 16 位，再 `UQXTN` 收窄到 8 位；plan9 arm64 命名表缺这两条助记符，同样按 `WORD` 编码落地。等价 C 形式为 lane 加 0x8000 后 `vshrq_n_s32` 算术右移，再显式夹限 0..255，最后 `vqmovun_s32` 加 `vqmovn_u16` 收窄存储；在契约范围内（见第 3 节）与指令逐位等价。
4. 装载与游标：样点行用 `VLD1 (R6)`（基址加 `start[k]<<1` 字节，C 内联 `vld1q_s16(mid + start[k])`）；权重流用两条 `VLD1.P 64(R3)` 多寄存器后索引装载，每 8 输出消耗 64 个 int16 权重，后索引步长必须等于寄存器组总字节数，错配会跳读或重叠读。
5. 循环节拍：源实现一次迭代产出 8 个输出（4 通道交织变体一次产 2 个输出、每 tap 一通道），移植时按输出的颗粒度组织循环与游标推进，不得混用两种颗粒度。

## 2. 档位设计

- scalar 档：逐输出 8 次 int32 乘加，加 0x8000 算术右移后分支夹限，标记 `no_vectorize`，作为差分基准。
- neon 档（默认）：每迭代 8 输出向量主体，n 非 8 倍数时用 scalar 体补尾；两档均只依赖 `<stdint.h>`（neon 另加 `<arm_neon.h>`），freestanding，无 libc 依赖。
- 不设 sve 档：gather 型行装载与固定 8 lane 结构在 SVE1 下无实测收益证据；若未来补档，先在 `armv8-a` 与 920B 完整 ISA 两档编译通过并经 ABBA 实测裁决。

## 3. 校验

- 差分基准：随机化 A/B 对比 scalar 与 neon，覆盖 n=0、n=1、n 非 8 倍数、start 非单调、和为负（结果 0）、和恰在进位边界（如 0x17FFF 应得 2，非舍入移位得 1）、和超过夹限上界（结果 255）各用例；两档逐字节一致才算通过。
- 权重归一化前提：定点权重按 Σ|w| ≲ 2^16 归一化，此时每输出累加和与和加 0x8000 都在 int32 内，C 移位与 SQRSHRUN 的无限精度舍入逐位等价；超出该范围的病态权重会先于实现差异破坏契约（汇编侧静默回绕），不在本算子收敛范围。
- 保护页：start[k]+7 的行读取与权重流按契约边界访问，最后一行恰在页尾时 neon 档不得越过 `start[k]+7` 读写。

## 4. 正例与反例

- 正例：`vmull_s16` + `vmlal_high_s16` 加宽累加，`vpaddq_s32` 两级归约，`vaddq_s32` 加 0x8000 后 `vshrq_n_s32`，`vmaxq_s32`/`vminq_s32` 夹限 0..255，`vqmovun_s32` + `vqmovn_u16` 收窄，`vst1_u8` 存储 8 字节；与 scalar 档逐位一致。
- 反例：用非舍入的 `vqshrun_n_s32` 替代舍入移位：正数和丢失舍入进位，和 0x17FFF 输出 1 而正确值是 2；或先按无符号数右移有符号和，再走无符号饱和，负数和会饱和成接近上限的亮度值而不是夹到 0，画面上表现为亮线。

## 5. 复用边界与路由互斥

- 本算子只收敛 8 tap 定点水平滤波。垂直滤波（`vertical` 词干）、灰度与 RGBA 浮点展开（`grayf64`/`rgbaf64` 词干）是邻近算子，双方排除表互斥；负向样本固定 `grayToF64`、`rgbaToF64` 路由到既有算子零变化。
- 路由要求函数名含 `horizontal` 且函数名含 `horizontal`/`taps`/`resample` 之一，priority 110；无魔数常量可用。
- 4 通道交织变体（一次 2 输出）与本算子同核，统一收敛到本条目，不为变体单开算子。

## 6. 关联资产

- kernel：`optimizations/kernels/pixel-hfilter8-taps`（scalar + neon 两档，`kp_pixel_hfilter8_scalar`/`kp_pixel_hfilter8_neon`）。
- 指令映射：`atoms/isa-mapping.csv` M10（SMULL/SMLAL2 加宽乘加）、M11（ADDP 成对归约）、M12（SQRSHRUN 舍入饱和移位）、M13（UQXTN 收窄）、M14（VLD1.P 多寄存器后索引装载）。
- 同域近邻：`pixel-gray-f64`、`pixel-rgba-f64`（像素展开）；词干互不相交，无抢占。
