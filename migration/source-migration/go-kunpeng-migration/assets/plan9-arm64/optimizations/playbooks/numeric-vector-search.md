# Playbook: 数值计算、向量检索与位图 SIMD 优化（`numeric-vector-search`）

> 适用形态：`brief.py` 检出 `wide_mul_acc`、`fp_vec_arith` 或 `bitwise_vec_logic`，且内核属于浮点点积、L2/Cosine 距离、量化 `u8/i8` 点积或位图集合运算。

## 1. x86 → ARM64 优化要点

1. 4 路 FMA 隐藏浮点乘加延迟：
   - 使用 `numeric_ops.h` 的 `kp_dot_f32_neon` / `kp_dot_f64_neon` / `kp_l2_sq_f32_neon` / `kp_l2_sq_f64_neon` 维持 4 组独立累加器，避免单累加器串行阻塞。
   - 余弦相似度采用 `kp_cosine_parts_f32_neon` / `kp_cosine_parts_f32_sve` 单遍同时归约 `dot`、`|a|^2` 与 `|b|^2`，减少两次内存遍历。
2. 量化 `u8`/`i8` 点积与 `asimddp` 分块防溢出：
   - 独立探测 `HWCAP` `ASIMDDP` 分派 `armv8-a+simd+dotprod`（`vdotq_u32` / `vdotq_s32`），基础 `armv8-a+simd` 使用 `vmull + vpadalq`。
   - 严禁把两轮 `vmull` 乘积累加进 16 位向量；所有 `u8/i8` 点积按 `<= 16384B` 分块折入 64 位标量防 32 位溢出。
3. 位图与汉明距离优化：
   - 集合基数优先采用 `kp_bitset_and_popcount_neon`（单遍 `AND + CNT`），避免先写临时交集再扫描；31 轮分块用 `vaddlvq_u8` 汇总。
4. 浮点 ULP 差分验证：
   - 只有接口允许舍入误差时才可重结合或融合乘加。用 `go_verify_gate.py render-float-diff --entry <符号> --ulp-tolerance <上限>` 生成驱动，真实调用前执行 `hitCount`。设置非负整数 ULP 上限，保留 `NaN`、`Inf` 和 `±0.0` 用例。
   - 运行驱动后，用 `pkg --stage full --diff-mode float-ulp --diff-manifest <清单> --expect-symbol <符号>` 校验每个入口的命中与实测最大 ULP。

## 2. 浮点中间值产生离散输出

最终写出字节、索引或位掩码时，用 `render-diff` 对照最终值。浮点 ULP 不能替代逐项相等。先对比源汇编与标量参考。结果不同时，记录差异，依据接口明确参考，并用源端样本和独立计算交叉核对。

- 前缀累加需还原各轮的分组、移位方向、跨组进位和尾部次序。分别改变加法次序和舍入方式，选择能检出差异的样本。覆盖量化阈值两侧、非有限值和不同尾长。
- 核对舍入状态、非规格化数、最值指令在 NaN 下的操作数顺序以及转换边界。若临时改变浮点环境，所有出口必须恢复调用前状态，并验证并发调用和短输入。不得直接假定默认就近舍入。
- 依赖浮点环境或禁止编译器融合时，在[实现计划](../../../../source-migration-scan/references/plan9/plan9-plan-records.md)给该入口指定 `strict_fp: true`。核对变体和真实编译记录的选项。严格模式不能拆开显式融合指令，也不能代替运算顺序核验。
- 正例是默认与尾部均按源序量化，短输入不改状态，归档重建的指令一致。反例是只给首次编译追加浮点参数，或只比对默认舍入模式下的一组普通值。

## 3. 常见正反例

- 正例（Good）：4 路独立 FMA、`<= 16KB` 分块防溢出；阶段 4 先按算子先验直出 `dotprod`/`neon` 默认档，仅在阶段 5 ABBA 退化时补测其他档位。
- 反例（Bad）：单累加器串行 `vfma`、两轮 `vmull` 暂存 16 位导致溢出，或在未测 `ASIMDDP` 时直接发射 `UDOT/SDOT`。
