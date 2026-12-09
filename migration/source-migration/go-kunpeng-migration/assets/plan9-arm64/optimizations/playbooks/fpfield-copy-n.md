# Playbook: 素数域元素定宽拷贝的常时全宽实现（`fpfield-copy-n`）

> 适用形态：函数名含 `gfpCopy`、`fpCopy`、`fieldCopy`、`copyLimbs` 等，签名为两个定宽 limb 数组整体拷贝，纯 Go 回退是逐 limb 赋值；amd64 汇编为两条 `MOVOU` 对拷或能力分派后的单条 `VMOVDQU`（YMM）加 `VZEROUPPER`，arm64 汇编为一条 `VLD1`/`VST1` 双寄存器对（`[V0.B16, V1.B16]`）。

## 1. x86 到 ARM64 的映射

1. 32 字节成对拷贝：amd64 两条 `MOVOU (16*i)` 装载加两条 `MOVOU Xn, (16*i)` 存储，对应 arm64 一条 `VLD1 (R_s), [V0.B16, V1.B16]` 加一条 `VST1 [V0.B16, V1.B16], (R_d)`（多寄存器形式，见 `atoms/isa-mapping.csv` F01）。
2. AVX2 单条 `VMOVDQU` 32 字节搬内在 arm64 展开为装载与存储各一条 NEON 指令，是形状改写而非逐条对译；`VZEROUPPER` 直接省略，NEON 没有脏上位状态，不得生成占位清零（见 F02）。
3. amd64 端常见运行时能力分派（比较 CPU 支持位后跳到高档标签）。arm64 单路实现没有分派；若保留多档，每个非末档必须以显式返回结束。上游曾因回退档末尾缺 `RET` 顺序贯穿进 AVX2 档标签，在不支持 AVX2 的机器上执行 YMM 指令直接崩溃，这是多档拷贝的高发缺陷。
4. 拷贝没有进位链，允许编译器向量化；定宽 limb 数在编译期已知时，朴素的 64 位循环会自动落成 `LDP/STP` 对或 NEON 多寄存器装载存储，与手写汇编形状一致。

## 2. 档位设计

- 仅保留 scalar 档（基线 armv8-a，无 intrinsics），不设 `no_vectorize` 约束：纯拷贝无串行依赖，向量化即收益。
- 不为拷贝手写 neon.c/sve.c 档：纯搬运通常受内存带宽限制，新增档位须经 920B 新旧 ABBA 对拍证明收益后再加。
- 固定位宽用宏生成薄包装（见 `optimizations/skeletons/fpfield-copy-fixed/skeleton.h`），编译期展开成直线搬运序列。

## 3. 边界与校验

- 常时纪律：不得因 `dst == src` 或空输入提前返回，全零元素也必须全宽拷贝；提前返回会泄漏指针相等关系并破坏直线形代码。
- 全宽纪律：任何档位都必须拷贝全部 n 个 limb，禁止只拷贝部分宽度；差分测试要包含非 AVX2 档与向量档的逐位一致性。
- 别名契约：`dst` 与 `src` 完全重合合法（恒等）；部分重叠属违约输入，行为不定义，需要重叠语义时应走通用 memmove 而非本原语。
- 长度契约：两切片较短者决定 limb 数，`dst` 多余 limb 保持不变；`n = 0` 为合法空操作。
- 表示无关：拷贝的是位模式本身，蒙哥马利形式与规范形式共用同一实现，不得在拷贝层解读或变换数值。

## 4. 复用边界

- `crypto_storage_ops.h` 的 `kp_fp_copy_limb_u64` 是本家族的共享热操作，与 `kp_fp_cmov_u64`、`kp_fp_cswap_mask_u64` 构成选择/交换/拷贝三元组，调用契约一致（n-limb、常时、无早退）。
- 字节级通用拷贝归 `mem_ops.h` 的 `kp_memcpy_inline`：变长缓冲、需要早退优化或 memmove 语义的场景不用本原语；本原语只服务定宽域元素的整宽拷贝。
- 拷贝结果与数值表示无关，因此可与域加、乘、约减等算子自由组合，不引入任何表示转换义务。

## 5. 关联资产

- kernel：`optimizations/kernels/fpfield-copy-n`（变长通用循环）。
- skeleton：`optimizations/skeletons/fpfield-copy-fixed`（固定位宽宏包装）。
- primitives：`crypto_storage_ops.h` 的 `kp_fp_copy_limb_u64`（复用 `kp_fp_cmov_u64`、`kp_fp_cswap_mask_u64` 同族契约）。
- 指令映射：`atoms/isa-mapping.csv` F01（MOVOU 对拷对应 VLD1/VST1 双寄存器形式）、F02（AVX2 单条拷贝展开与 VZEROUPPER 省略）。
